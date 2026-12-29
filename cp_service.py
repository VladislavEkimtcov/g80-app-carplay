# -*- coding: utf-8 -*-
"""CarPlay service: the companion process the Apps launcher starts at boot (spec apps/specs/30_launcher.md
section 10, spec 80 section 10).

    started by g80launcher as bin/carplay-service (meego, cwd /, fd 3 = g80svc/1, no window)

It reads CarPlay's options (data/config.txt, a Documents/carplay/config.txt copy wins, cp_proto.parse_config)
and acts on three of them:

* CARPLAY_ON_PLUG=1: watch the console USB port (1-1, docs/47) once a second; when an iPhone (USB vendor
  05ac) appears there, ask the launcher to open CarPlay ("open"). The app does the rest (its own plug
  handling, PLUG_SETTLE, the role switch, AUTO_FG). Not a plug-in: the iPhone coming back on the port while
  the CarPlay engine runs or within ENGINE_QUIET_S after it ended (that is the engine's own switch back to
  host mode, e.g. after "Stop CarPlay"), and an iPhone already there when a crashed service is restarted.
  The launcher never interrupts the owner: another app open, Settings on the screen = "busy", dropped.
* WARM_AT_BOOT=1: start cp_warm.py to prewarm the MSVDX decoder out of sight in the bottom (rear-display)
  half of the 1280x1440 X screen (y = 720, car-proven by PARK=1) and keep it parked there until CarPlay
  starts (or reverse camera AppCamera appears, or WARM_AT_BOOT is turned off). The clip is copied into RAM
  (/tmp/g80carplay_warm) so pulling the card never holds an open handle on it.

* MUSIC=1 (the audio relay): a CarPlay tile in the car's Home > Media while the iPhone is there (cp_tile.py, which this
  service starts from a copy in RAM, tells when to show it, and cleans up after; spec 80 section 13). A tap on
  it = "open".

The first two are on by default since 1.3.0 (owner 2026-12-21). Three guards sit in front of them:

* Battery guard (PowerGate): the unit also boots on the battery with the car off. While MICOM says the car
  is off (no ACC, no IGN), nothing is warmed or primed and no iPhone opens CarPlay; the parked decoder is
  released when the car goes off, and an iPhone already plugged in when the car comes on counts as a
  plug-in.
* Boot prime (Primer, once per boot, car on, WARM_AT_BOOT=1): cp_root.sh g80carplay-prime through the root
  route: the engine copied into RAM and compiled once (later starts copy from there), the native helpers
  checked, and the console port readied - /dev/mfd-iap2 and the role-switch socket checked, the MFi chip's
  certificate read once into RAM so a plug-in never reads the chip while the car's own iPod check uses it.
  A USB storage device on the console port cancels the port part (the port stays the car's: music, a
  recovery stick). While the prime runs (<= 20 s) no open is asked.

Both 0: nothing at all - no line to the launcher, no write - exit 0 (the launcher does not restart a
service that exits 0). While running, the service also reloads Documents/carplay/config.txt when its mtime
changes (so MENU toggles apply live). The log goes to Documents/carplay/service.log (64 KB + one old file):
lines are kept in memory and written in small batches, each inside an "rw" ... "ro" window from the launcher,
so the card is read-only the rest of the time. Python 2.6 (the head unit) and 3 (host tests).

Test hooks: CP_USB_ROOT (stands in for /sys/bus/usb/devices), CP_ENGINE_PID (the engine's pid file),
CP_POWER_FILE (the car's power state), CP_PRIME_CMD / CP_PRIME_BASE (the boot prime),
CP_WARM_DIR (stands in for /tmp/g80carplay_warm), CP_WARM_CMD (replaces cp_warm.py), CP_TILE_DIR / CP_TILE_CMD (the tile), CP_SVC_POLL (seconds
between looks), CP_SVC_QUIET (ENGINE_QUIET_S).
"""
import errno
import fcntl
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import time

sys.dont_write_bytecode = True        # never a .pyc on the card (it may be rw for an app right now)
HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, 'lib'), HERE):        # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.insert(0, _p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import cp_proto as P  # noqa: E402


def read_kv(path):
    """Tiny KEY=VALUE reader (avoids importing x15_common at boot when both options are 0)."""
    out = {}
    try:
        for line in open(path).read().splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                out[k.strip()] = v.strip()
    except (IOError, OSError):
        pass
    return out

PHONE_VENDOR = '05ac'
CONSOLE_PORT = '1-1'                   # the car's console port (type 17, excursion 1; docs/47)
POLL_S = 1.0
ENGINE_QUIET_S = 10.0
AUDIO_SOCK = '/tmp/g80carplay_audio.sock'      # cp_share.SOCK
ENGINE_PID = '/tmp/g80carplay/engine.pid'
WARM_DIR = '/tmp/g80carplay_warm'
WARM_CAM_RETRY_S = 5.0
WARM_MAX_RETRIES = 3
WARM_MAX_FAILS = 2
WARM_MAX_IDLE_YIELDS = 60                # camera up when the warmer starts (nothing started): 60 x 5 s
LOG_CAP = 64 * 1024
LOG_KEEP = 200                         # lines kept in memory while the card cannot be written
FLUSH_GAP_S = 5.0
FLUSH_RETRY_S = 60.0
REQ_TIMEOUT_S = 6.0
OPEN_RETRIES = 2                       # a transient "busy" (too-soon, starting) is asked again 3 s later
OPEN_RETRY_S = 3.0


def load_config(app_dir, data_dir, notes=None):
    """CarPlay's config: the shipped data/config.txt, then the card's Documents copy (it wins)."""
    cfg = None
    for p in (os.path.join(app_dir, 'data', 'config.txt'), os.path.join(data_dir, 'config.txt')):
        try:
            text = open(p).read()
        except (IOError, OSError):
            continue
        cfg = P.parse_config(text, cfg, notes)
    return cfg or P.parse_config('')


def phone_on_port(usb_root, port=CONSOLE_PORT):
    """True when an Apple device is on the port (the port's device itself, or one behind a hub on it)."""
    try:
        names = os.listdir(usb_root)
    except OSError:
        return False
    for n in names:
        if ':' in n or not (n == port or n.startswith(port + '.')):
            continue
        try:
            if open(os.path.join(usb_root, n, 'idVendor')).read().strip().lower() == PHONE_VENDOR:
                return True
        except (IOError, OSError):
            continue
    return False


def engine_alive(path):
    try:
        v = open(path).read().strip()
    except (IOError, OSError):
        return False
    return v.isdigit() and P.engine_running(int(v))


class PlugWatch(object):
    """Decides when a look at the port is a plug-in that should open CarPlay (host-tested)."""

    def __init__(self, restarted, quiet_s=ENGINE_QUIET_S):
        self.was = None                    # nothing seen yet
        self.restarted = restarted         # a restarted service: an iPhone already there is not a plug-in
        self.quiet_s = quiet_s
        self.engine_t = None               # last time the engine was seen running

    def step(self, present, engine, now):
        """('open', why), ('note', text) or None."""
        if engine:
            self.engine_t = now
        was, self.was = self.was, present
        if not present:
            if was:
                return ('note', 'iPhone left the console port')
            return None
        if was:
            return None
        if was is None and self.restarted:
            return ('note', 'iPhone already on the console port at a service restart: not opened')
        if engine or (self.engine_t is not None and now - self.engine_t < self.quiet_s):
            return ('note', 'iPhone on the console port while / right after a CarPlay session: not opened')
        if was is None:
            return ('open', 'iPhone on the console port at start')
        return ('open', 'iPhone plugged in')


class AudioBridge(object):
    """The car's sound is shared out by the launcher (1.11.0, G80_AUDIO=1; spec 80 section 11.7), and CarPlay's sound is made
    in the receiver, a root process without a line to it. So "audio ..." and "keys ..." (the wheel, 1.13.0) lines pass through here, both ways. This end decides
    nothing; it lets go for a receiver that is gone or hangs. Served by Chan.poll(), so also while a request waits."""
    GONE_S = 1.0                           # the receiver ended: its helpers close the channel and give the source back
    BEAT_S = 15.0                          # it says something every 2 s; cp_snd.py closes a channel after 15 s, too
    STOP_S = 2.5                           # the launcher kills this service after 3 s

    def __init__(self, send, log, path=None):
        self.send, self.log = send, log
        self.path = path or os.environ.get('CP_AUDIO_SOCK') or AUDIO_SOCK
        self.srv = self.conn = None
        self.buf = b''
        self.beat_t = 0.0
        self.gone_t = self.stop_t = None
        self.held = {'music': False, 'voice': False}
        self.keys = False                  # the receiver has buttons of the wheel
        self.said, self.lines = {}, 0      # what the log has of the sound and the buttons
        try:
            if os.path.lexists(self.path):
                os.unlink(self.path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)          # ours and root's
            try:
                s.bind(self.path)
            finally:
                os.umask(old)
            s.listen(2)
            s.setblocking(0)
            self.srv = s
        except (IOError, OSError, socket.error) as e:
            self.log.add('audio: no socket for the receiver: %r' % (e,))

    def fds(self):
        return [s for s in (self.srv, self.conn) if s is not None]

    def done(self, why):
        for what in ('music', 'voice'):
            if self.held[what]:
                self.held[what] = False
                self.send('audio done %s %s' % (what, why))
        self.gone_t = self.stop_t = None

    def drop(self, why):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
            self.log.add('audio: the receiver is gone (%s)' % why)
            if self.keys:
                self.keys = False
                self.send('keys off')

    def work(self, ready, now):
        if self.srv in ready:
            try:
                c = self.srv.accept()[0]
            except (socket.error, OSError):
                c = None
            if c is not None and not peer_ok(c):
                c.close()
            elif c is not None:
                self.drop('a new one')
                self.done('end')
                c.setblocking(0)
                self.conn, self.buf, self.beat_t = c, b'', now
                self.said, self.lines = {}, 0
                self.log.add('audio: the receiver asks through this service')
        elif self.conn in ready:
            try:
                data = self.conn.recv(4096)
            except (socket.error, OSError):
                data = b''
            if not data:
                self.drop('its end')
                self.gone_t = now
            else:
                self.beat_t = now
                lines = (self.buf + data).split(b'\n')
                self.buf = lines.pop()[-1000:]
                for x in lines:
                    if x.startswith((b'audio ', b'keys ')):
                        self.up(x.decode('ascii', 'replace'))
        if self.gone_t is not None and now - self.gone_t >= self.GONE_S:
            self.done('phone-gone')
        if self.conn is not None and now - self.beat_t > self.BEAT_S:
            self.drop('it hangs')
            self.done('device')
        if self.stop_t is not None and now - self.stop_t > self.STOP_S:
            self.stop_t = None
            if self.held['music']:
                self.held['music'] = False
                self.send('audio done music device')
                self.drop('it did not let go')
                self.gone_t = now if self.held['voice'] else None

    LINES = 400                            # log lines for one receiver

    def tell(self, what, line):
        if self.said.get(what) == line and what != 'press':
            return
        self.said[what] = line
        self.lines += 1
        if self.lines <= self.LINES:
            self.log.add('%s: %s%s' % (what, line, ' (the last of these lines for this receiver)' if self.lines == self.LINES else ''))

    def note(self, p):
        """The log: who has the music, whether the launcher holds the wheel's buttons for us, and each press that we got."""
        w = p[1:2]
        if p[0] == 'keys':
            if w in (['ready'], ['lost'], ['no']):
                self.tell('wheel', ' '.join(p[1:]))
            elif w == ['off'] or w == ['on'] and self.said.get('wheel') in (None, 'off'):
                self.tell('wheel', w[0])
            elif w == ['voice']:
                self.tell('voice button held', p[2:] == ['1'] and 'ours' or 'the car\'s')
            elif w in (['hold'], ['tap']) or w in (['call'], ['end']) and p[2:] == ['1']:
                self.tell('press', w[0])
        elif w == ['key']:
            if p[3:] == ['1']:
                self.tell('press', 'SEEK %s' % p[2])
        elif w == ['want'] and self.said.get('music', '').startswith('no'):
            pass                           # refused, it asks again twice a second
        elif p[2:3] == ['music'] or w in (['hold'], ['go']):
            self.tell('music', ' '.join(p[1:]))

    def up(self, line):
        p = line.split()
        self.note(p)
        if p[0] == 'keys':
            if p[1:2] in (['on'], ['off']):
                self.keys = p[1] == 'on'
        elif p[1:2] == ['want']:
            self.held['music' if p[2:3] == ['music'] else 'voice'] = True
        elif p[1:2] == ['done'] and len(p) > 2 and p[2] in self.held:
            self.held[p[2]] = False
            if p[2] == 'music':
                self.stop_t = None
        self.send(line)

    def down(self, line, now):
        """A line of the launcher."""
        p = line.split()
        self.note(p)
        what = 'music' if p[2:3] == ['music'] or p[1:2] == ['hold'] else 'voice'
        if p[0] == 'keys':
            pass
        elif p[1:2] == ['no']:
            self.held[what] = False
        elif p[1:2] == ['stop'] and self.held['music']:
            self.stop_t = now
        if self.conn is not None:
            try:
                self.conn.sendall((line + '\n').encode('ascii', 'replace'))
                return
            except (socket.error, OSError):
                self.drop('it does not read')
        if p[0] == 'keys':
            return                         # "keys off" was said when it went
        if p[1:2] in (['yes'], ['stop'], ['hold']) and self.gone_t is None:
            self.held[what] = False
            self.send('audio done %s phone-gone' % what)

    def close(self):
        for s in self.fds():
            s.close()
        self.srv = self.conn = None
        try:
            os.unlink(self.path)
        except OSError:
            pass


def peer_ok(sock):
    """The other end is root or this user."""
    if not sys.platform.startswith('linux'):
        return True
    try:
        return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, 17, 12))[1] in (0, os.getuid())     # SO_PEERCRED
    except (socket.error, struct.error):
        return False


class Chan(object):
    """g80svc/1 on fd 3: lines in, one request at a time."""

    def __init__(self, sock):
        self.sock = sock
        self.side = None                   # the AudioBridge
        self.buf = b''
        self.lines = []
        self.eof = False

    def send(self, line):
        try:
            self.sock.sendall((line + '\n').encode('ascii', 'replace'))
        except socket.error:
            self.eof = True

    def poll(self, timeout, also=None):
        """also: another fd to wake up for. True when it has something."""
        if self.eof:
            time.sleep(min(timeout, 0.2))
            return False
        side = self.side.fds() if self.side is not None else []
        try:
            r = select.select([self.sock] + ([also] if also is not None else []) + side, [], [],
                              max(0.0, min(timeout, 0.25) if side else timeout))[0]
        except select.error:
            return False
        if self.sock in r:
            self.receive()
        if self.side is not None:
            while [x for x in self.lines if x.startswith(('audio ', 'keys '))]:     # they never wait for an answer to a request
                for i, x in enumerate(self.lines):
                    if x.startswith(('audio ', 'keys ')):
                        self.side.down(self.lines.pop(i), time.time())
                        break
            self.side.work(r, time.time())
        return also is not None and also in r

    def receive(self):
        try:
            data = self.sock.recv(4096)
        except socket.error as e:
            if e.args and e.args[0] in (errno.EAGAIN, errno.EINTR):
                return
            data = b''
        if not data:
            self.eof = True
            return
        self.buf += data
        while b'\n' in self.buf:
            line, self.buf = self.buf.split(b'\n', 1)
            self.lines.append(line.decode('ascii', 'replace'))
        if len(self.buf) > 4096:
            self.buf = b''

    def request(self, line, prefixes, timeout, on_other):
        """Send line; the first answer line starting with one of prefixes (None: timeout or the launcher
        gone). Other lines go to on_other."""
        self.send(line)
        end = time.time() + timeout
        while not self.eof:
            while self.lines:
                got = self.lines.pop(0)
                for p in prefixes:
                    if got == p or got.startswith(p + ' '):
                        return got
                on_other(got)
            left = end - time.time()
            if left <= 0:
                return None
            self.poll(left)
        return None


class SvcLog(object):
    """Lines in memory, written to Documents/carplay/service.log in batches inside an rw window."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, 'service.log') if data_dir else None
        self.pending = []
        self.dropped = 0
        self.next_flush = 0.0

    def add(self, text):
        self.pending.append('%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), text))
        if len(self.pending) > LOG_KEEP:
            self.pending.pop(0)
            self.dropped += 1

    def write(self):
        """Append the pending lines (the card must be writable now). True on success."""
        if not self.path or not self.pending:
            return True
        try:
            d = os.path.dirname(self.path)
            if not os.path.isdir(d):
                os.makedirs(d)
            try:
                if os.path.getsize(self.path) > LOG_CAP:
                    os.rename(self.path, self.path + '.1')
            except OSError:
                pass
            f = open(self.path, 'a')
            try:
                if self.dropped:
                    f.write('(%d older lines were dropped: the card could not be written)\n' % self.dropped)
                f.write('\n'.join(self.pending) + '\n')
                f.flush()
                os.fsync(f.fileno())
            finally:
                f.close()
        except (IOError, OSError):
            return False
        self.pending = []
        self.dropped = 0
        return True


def config_mtime(data_dir):
    if not data_dir:
        return None
    try:
        return os.stat(os.path.join(data_dir, 'config.txt')).st_mtime
    except OSError:
        return None


class WarmSupervisor(object):
    """Starts and supervises cp_warm.py (out-of-sight MSVDX prewarmer at y = 720)."""

    def __init__(self, app_dir, warm_dir, log, warm_cmd=None):
        self.app_dir = app_dir
        self.warm_dir = warm_dir
        self.log = log
        self.warm_cmd = warm_cmd
        self.proc = None
        self.released = False
        self.failed = False
        self.cam_retries = 0
        self.idle_yields = 0
        self.fails = 0
        self.retry_at = 0.0
        self.last_state = ''

    def reset(self):
        self.released = False
        self.failed = False
        self.cam_retries = 0
        self.idle_yields = 0
        self.fails = 0
        self.retry_at = 0.0

    def _prepare_dir(self):
        if not os.path.isdir(self.warm_dir):
            os.makedirs(self.warm_dir)
        try:
            os.chmod(self.warm_dir, 0o755)
        except OSError:
            pass
        rel = os.path.join(self.warm_dir, 'release')
        if os.path.exists(rel):
            try:
                os.remove(rel)
            except OSError:
                pass
        src_clip = os.path.join(self.app_dir, 'data', 'prewarm.h264')
        dst_clip = os.path.join(self.warm_dir, 'prewarm.h264')
        if os.path.exists(src_clip) and not os.path.exists(dst_clip):
            shutil.copy(src_clip, dst_clip)
        reg = os.path.join(self.warm_dir, 'registry.bin')
        if os.path.exists('/app/bin/gst-registry') and not os.path.exists(reg):
            try:
                shutil.copy('/app/bin/gst-registry', reg)
            except (IOError, OSError):
                pass
        return dst_clip, reg

    def start(self, cfg, now):
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            clip, reg = self._prepare_dir()
        except (IOError, OSError) as e:
            self.log.add('boot warm: failed to prepare %s: %r' % (self.warm_dir, e))
            self.failed = True
            return False
        if not os.path.exists(clip) and not self.warm_cmd:
            self.log.add('boot warm: missing prewarm clip %s' % clip)
            self.failed = True
            return False
        env = dict(os.environ)
        env['CP_WARM_DIR'] = self.warm_dir
        env['DISPLAY'] = env.get('DISPLAY') or ':0'
        if 'XAUTHORITY' not in env and os.path.exists('/home/meego/.Xauthority'):
            env['XAUTHORITY'] = '/home/meego/.Xauthority'
        if os.path.exists(reg):
            env['GST_REGISTRY'] = reg
        env['PYTHONPATH'] = os.path.join(self.app_dir, 'lib')
        if self.warm_cmd:
            cmd = self.warm_cmd.split() + [self.warm_dir, clip, str(cfg['PREWARM_SECS']), str(cfg['PREWARM_PICS'])]
        else:
            cmd = [sys.executable or 'python', '-B', os.path.join(HERE, 'cp_warm.py'),
                   self.warm_dir, clip, str(cfg['PREWARM_SECS']), str(cfg['PREWARM_PICS'])]
        try:
            devnull = open(os.devnull, 'w')
            try:
                self.proc = subprocess.Popen(cmd, stdin=open(os.devnull), stdout=devnull, stderr=devnull,
                                             env=env, cwd='/', close_fds=True)
            finally:
                devnull.close()
        except (IOError, OSError) as e:
            self.log.add('boot warm: start failed: %r' % (e,))
            self.fails += 1
            self.failed = (self.fails >= WARM_MAX_FAILS)
            self.retry_at = now + WARM_CAM_RETRY_S
            return False
        self.log.add('boot warm started (pid %d, dir %s)' % (self.proc.pid, self.warm_dir))
        self.last_state = 'starting'
        return True

    def stop(self, reason):
        if self.proc is None:
            return
        try:
            f = open(os.path.join(self.warm_dir, 'release'), 'w')
            f.write(reason + '\n')
            f.close()
        except (IOError, OSError):
            pass
        p = self.proc
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
            end = time.time() + 2.0        # its own shutdown kills the decoder (<= 0.8 s) first
            while p.poll() is None and time.time() < end:
                time.sleep(0.05)
            if p.poll() is None:
                try:
                    p.kill()
                    p.wait()
                except OSError:
                    pass
        self.proc = None
        self.last_state = 'stopped'
        self.reap_decoder()
        self.log.add('boot warm stopped (%s)' % reason)

    def reap_decoder(self):
        """A warmer that died (or was killed) without its shutdown leaves its gst decoder running with no
        window: kill it, it must not keep the video plane."""
        try:
            import cp_warm
            if cp_warm.kill_orphan_decoder(self.warm_dir):
                self.log.add('boot warm: killed the orphaned decoder')
        except Exception as e:
            self.log.add('boot warm: decoder check failed: %r' % (e,))

    def tick(self, now, enabled, engine_running, cfg):
        if not enabled:
            if self.proc is not None:
                self.stop('disabled')
            self.reset()
            return
        if self.proc is not None:
            st = read_kv(os.path.join(self.warm_dir, 'status'))
            cur = st.get('state', '')
            if cur and cur != self.last_state:
                self.last_state = cur
                if cur == 'warm':
                    self.log.add('boot warm ready (rung=%s pics=%s wid=%s)' % (
                        st.get('rung', '?'), st.get('pics', '0'), st.get('wid', '?')))
            rc = self.proc.poll()
            if rc is not None:
                self.proc = None
                why = st.get('reason', '')
                self.log.add('boot warm exited (rc=%d state=%s reason=%s)' % (rc, cur or '?', why or '-'))
                if cur not in ('released', 'stopped', 'camera-yield', 'failed'):
                    self.reap_decoder()            # died mid-way (crash, kill): no shutdown of its own
                if cur == 'released':
                    self.released = True
                elif cur == 'camera-yield' and why in ('camera-at-start', 'camera-check-at-start') \
                        and self.idle_yields < WARM_MAX_IDLE_YIELDS:
                    # reverse at boot (backing out): nothing was started, so this is no failure; look again
                    # in 5 s rather than giving up for the drive after three looks
                    self.idle_yields += 1
                    self.retry_at = now + WARM_CAM_RETRY_S
                elif cur == 'camera-yield':
                    self.cam_retries += 1
                    if self.cam_retries <= WARM_MAX_RETRIES:
                        self.retry_at = now + WARM_CAM_RETRY_S
                    else:
                        self.failed = True
                        self.log.add('boot warm: camera yield limit reached for this boot')
                else:
                    self.fails += 1
                    if self.fails >= WARM_MAX_FAILS:
                        self.failed = True
                    else:
                        self.retry_at = now + WARM_CAM_RETRY_S
            return
        if engine_running:
            return
        if not self.released and not self.failed and now >= self.retry_at:
            self.start(cfg, now)


# ------------------------------------------------------------------ the CarPlay tile in Home > Media
TILE_DIR = '/tmp/g80carplay_tile'
TILE_FILES = ('cp_clock.py', 'cp_tile.py', 'qm_patch.py', 'cp_app.py', 'cp_proto.py')
TILE_HIDE_S = 15.0        # the iPhone gone this long before the tile goes (it leaves and returns around a session)
TILE_STOP_S = 4.0         # cp_tile.py puts everything back in well under this
TILE_MAX_FAILS = 3
TILE_RETRY_S = 5.0
TILE_PLAY_S = 40.0        # a cold start of CarPlay takes this long at worst
PORT_KEYS = 47025         # the receiver's key socket (cp_engine.PORT_KEYS)


class TileSupervisor(object):
    """Runs cp_tile.py, from RAM (the card can be pulled) and in a session of its own: the launcher kills this
    service's process group when the card goes, and the helper must live to put the car's menu back. If the
    helper dies, the overlays are taken off here."""

    def __init__(self, app_dir, tile_dir, log, cmd=None):
        self.app_dir, self.tile_dir, self.log, self.cmd = app_dir, tile_dir, log, cmd
        self.proc = None
        self.buf = b''
        self.sent = None
        self.seen_t = None                 # last time the iPhone (or CarPlay) was there
        self.fails = 0
        self.retry_at = 0.0
        self.runs = 0
        self.swept = False

    def sweep(self):
        """Overlays without their helper. The paths left on (none, unless umount failed)."""
        try:
            import cp_tile
            if cp_tile.mounts():
                left = cp_tile.lift()
                self.log.add('tile: overlays of an ended helper taken off%s' % (
                    '' if not left else ', except %s' % ' '.join(left)))
        except Exception as e:
            self.log.add('tile: sweep failed: %r' % (e,))

    def start(self, now):
        self.runs += 1
        ram = os.path.join(self.tile_dir, 'run.%d.%d' % (os.getpid(), self.runs))
        try:
            if os.path.isdir(self.tile_dir):
                for n in os.listdir(self.tile_dir):        # a removed file stays whole for a menu that has it open
                    if n.startswith('run.'):
                        shutil.rmtree(os.path.join(self.tile_dir, n), ignore_errors=True)
            os.makedirs(ram)
            for f in TILE_FILES:
                shutil.copy(os.path.join(self.app_dir, 'lib', f), ram)
            for f in os.listdir(os.path.join(self.app_dir, 'data', 'tile')):
                shutil.copy(os.path.join(self.app_dir, 'data', 'tile', f), ram)
                os.chmod(os.path.join(ram, f), 0o644)
            cmd = self.cmd.split() if self.cmd else [sys.executable or 'python', '-B', os.path.join(ram, 'cp_tile.py')]
            err = open(os.path.join(self.tile_dir, 'err.txt'), 'w')
            try:
                self.proc = subprocess.Popen(cmd + [ram], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                             cwd='/', close_fds=True, preexec_fn=os.setsid)
            finally:
                err.close()
        except (IOError, OSError) as e:
            self.fails += 1
            self.retry_at = now + TILE_RETRY_S
            self.log.add('tile: not started: %r' % (e,))
            return
        fd = self.proc.stdout.fileno()
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)
        self.buf, self.sent = b'', None

    def fd(self):
        return self.proc.stdout.fileno() if self.proc is not None else None

    def lines(self):
        try:
            data = os.read(self.proc.stdout.fileno(), 8192)
        except OSError:
            data = b''
        self.buf += data
        out = self.buf.split(b'\n')
        self.buf = out.pop()[-4096:]
        return [x.decode('ascii', 'replace') for x in out]

    def stop(self, why):
        if self.proc is None:
            return
        p, self.proc = self.proc, None
        try:
            p.stdin.close()
        except (IOError, OSError):
            pass
        for act, wait in ((None, TILE_STOP_S), (p.terminate, 1.0), (p.kill, 1.0)):
            if act is not None:
                try:
                    act()
                except OSError:
                    pass
            end = time.time() + wait
            while p.poll() is None and time.time() < end:
                time.sleep(0.02)
            if p.poll() is not None:
                break
        p.stdout.close()
        self.sweep()
        self.log.add('tile: off (%s)' % why)

    def tick(self, now, enabled, there, updating):
        """One look. True when the tile was tapped."""
        if not self.swept:
            self.swept = True
            self.sweep()                   # an earlier service and its helper both killed
        if not enabled or updating:
            self.stop('a card update is running' if updating else 'switched off')
            if not enabled:
                self.fails = 0
            return False
        if there:
            self.seen_t = now
        want = self.seen_t is not None and now - self.seen_t < TILE_HIDE_S
        if self.proc is None:
            if self.fails >= TILE_MAX_FAILS or now < self.retry_at:
                return False
            self.start(now)
            if self.proc is None:
                return False
        tapped = False
        for line in self.lines():
            if line == 'tap':
                tapped = True
            elif line.startswith('log '):
                self.log.add('tile: ' + line[4:])
        if self.proc.poll() is not None:
            self.log.add('tile: the helper ended by itself (%s)' % self.proc.returncode)
            self.proc = None
            self.sweep()
            self.fails += 1
            self.retry_at = now + TILE_RETRY_S
        elif want != self.sent:
            self.sent = want
            try:
                self.proc.stdin.write(('want %d\n' % want).encode('ascii'))
                self.proc.stdin.flush()
            except (IOError, OSError):
                pass                       # it just died: seen at the next look
        return tapped


# ------------------------------------------------------------------ the car's power state (battery guard)
POWER_POLL_ON_S = 10.0
POWER_POLL_OFF_S = 5.0


def parse_last_status(raw):
    """MICOM's LgeDBus_AskSysLastStatus reply (3 bytes; docs/36 section 1.2, car 2026-11-21: 03 23 0b) ->
    'on' (ACC: byte 2 bit 0, or IGN: byte 1 bit 1) / 'off' / None (not a reply)."""
    try:
        b = [int(x) & 0xff for x in raw]
    except (TypeError, ValueError):
        return None
    if len(b) < 3:
        return None
    return 'on' if (b[2] & 0x01) or (b[1] & 0x02) else 'off'


class PowerGate(object):
    """Is the car on? The unit also boots on the battery with the car off (a door opened) and runs a while:
    nothing of CarPlay's warm-up may run then (owner 2026-12-21: a car used as a storage shed must not go
    flat). Asks MICOM over the session bus (com.lge.car.micom /SysInfo, as AppSettings and the shell do)
    every 10 s while on, 5 s while off. 'unknown' (no bus, no answer) is treated as on and logged: the
    warm-up is a few seconds of work and the unit's own power-off is MICOM's, which nothing here can hold.
    Test hook: CP_POWER_FILE (its text 'on' / 'off'; anything else = no answer)."""

    def __init__(self, log):
        self.log = log
        self.state = 'unknown'
        self.next_t = 0.0
        self.obj = None
        self.why = ''
        self.unknown_logged = False
        self.changed = None

    def query(self):
        f = os.environ.get('CP_POWER_FILE')
        if f:
            try:
                v = open(f).read().strip()
            except (IOError, OSError):
                v = ''
            self.why = 'test file'
            return v if v in ('on', 'off') else None
        if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
            self.why = 'no session bus address'          # never let libdbus autolaunch a bus of its own
            return None
        try:
            if self.obj is None:
                import dbus
                self.obj = dbus.SessionBus().get_object('com.lge.car.micom', '/SysInfo', introspect=False)
            try:
                raw = self.obj.LgeDBus_AskSysLastStatus(dbus_interface='com.lge.car.micom.sysinfo', timeout=3.0)
            except TypeError:
                raw = self.obj.LgeDBus_AskSysLastStatus(dbus_interface='com.lge.car.micom.sysinfo')
        except Exception as e:
            self.obj = None
            self.why = 'MICOM did not answer: %s' % (str(e)[:80],)
            return None
        v = parse_last_status(raw)
        self.why = 'MICOM' if v else 'MICOM reply %r' % (list(raw)[:8],)
        return v

    def tick(self, now):
        """The state ('on' / 'off' / 'unknown'); (old, new) in self.changed when it changed this tick."""
        self.changed = None
        if now < self.next_t:
            return self.state
        v = self.query() or 'unknown'
        self.next_t = now + (POWER_POLL_OFF_S if v == 'off' else POWER_POLL_ON_S)
        if v != self.state:
            self.changed = (self.state, v)
            if v == 'unknown':
                if not self.unknown_logged:
                    self.unknown_logged = True
                    self.log.add('power: unknown (%s): treated as on' % self.why)
            else:
                self.log.add('power: car %s (%s)' % (v, self.why))
            self.state = v
        return self.state

    def on(self):
        return self.state != 'off'


# ------------------------------------------------------------------ the boot prime (root, once per boot)
PRIME_BASE = '/tmp/g80carplay'
PRIME_TIMEOUT_S = 40.0


def storage_on_port(usb_root, port=CONSOLE_PORT):
    """A USB mass-storage device (interface class 08) on the console port or behind a hub on it."""
    try:
        names = os.listdir(usb_root)
    except OSError:
        return False
    for n in names:
        dev = n.split(':')[0]
        if not (dev == port or dev.startswith(port + '.')):
            continue
        attr = 'bInterfaceClass' if ':' in n else 'bDeviceClass'
        try:
            if open(os.path.join(usb_root, n, attr)).read().strip() == '08':
                return True
        except (IOError, OSError):
            continue
    return False


class Primer(object):
    """Runs cp_root.sh g80carplay-prime once per boot (the RAM stage, the native helpers, the console port
    and the chip certificate; cp_prime.py) through the factory sudoers route, as cp_app.py starts the
    engine. Never during a card update, never while the engine runs. Test hooks: CP_PRIME_CMD (instead of
    the sudo route), CP_PRIME_BASE."""

    def __init__(self, app_dir, log, usb_root, cmd=None, base=None):
        self.app_dir, self.log, self.usb_root = app_dir, log, usb_root
        self.cmd = cmd if cmd is not None else os.environ.get('CP_PRIME_CMD', '')
        self.base = base or os.environ.get('CP_PRIME_BASE') or PRIME_BASE
        self.proc = None
        self.t0 = 0.0
        self.tried = False

    def status_path(self):
        return os.path.join(self.base, 'stage', 'prime.txt')

    def done_this_boot(self):
        return os.path.exists(self.status_path())        # /tmp is RAM: gone at the next boot

    def running(self):
        return self.proc is not None

    def start(self, now):
        self.tried = True
        if self.done_this_boot():
            self.log.add('boot prime: already done this boot')
            return
        storage = storage_on_port(self.usb_root)
        args = ['g80carplay-prime', self.app_dir] + (['--no-port'] if storage else [])
        if storage:
            self.log.add('boot prime: a USB storage device is on the console port: the port is left to the car '
                         '(no port prime); the RAM stage is still made')
        routed = False
        if self.cmd:
            cmd = self.cmd.split() + args
        else:
            import cp_app
            if cp_app.update_running():
                self.log.add('boot prime: a card update is running: skipped')
                return
            root_sh = os.path.join(self.app_dir, 'bin', 'cp_root.sh')
            if os.getuid() == 0:
                cmd = ['/bin/bash', root_sh] + args
            else:
                why = cp_app.take_route(root_sh)
                if why:
                    self.log.add('boot prime: %s: skipped' % why)
                    return
                cmd = ['sudo', '-n', cp_app.ROUTE] + args
                routed = True
        try:
            devnull = open(os.devnull, 'w')
            try:
                self.proc = subprocess.Popen(cmd, stdin=open(os.devnull), stdout=devnull, stderr=devnull,
                                             cwd='/', close_fds=True)
            finally:
                devnull.close()
        except (IOError, OSError) as e:
            if routed:
                cp_app.release_route(0)
            self.log.add('boot prime: start failed: %r' % (e,))
            return
        if routed:
            cp_app.release_route()
        self.t0 = now
        self.log.add('boot prime started (pid %d)' % self.proc.pid)

    def tick(self, now):
        if self.proc is None:
            return
        rc = self.proc.poll()
        if rc is None:
            if now - self.t0 < PRIME_TIMEOUT_S:
                return
            try:
                self.proc.kill()
                self.proc.wait()
            except OSError:
                pass
            rc = 'killed after %d s' % PRIME_TIMEOUT_S
        self.proc = None
        st = read_kv(self.status_path())
        self.log.add('boot prime ended (%s, %.1f s): %s' % (rc, now - self.t0, ' '.join(
            ['%s=%s' % (k, st[k]) for k in ('state', 'port', 'chip_cert', 'native_lib', 'native_stream', 'otg_mode')
             if k in st]) or 'no status'))


def card_update_running():
    """True while a card update or install/restore card (UISM's /tmp/AppUpgrade, not CarPlay's own use of the
    route) runs. The service then asks for no rw/ro (the launcher's remounts of /navi under a running
    installer cut its writes short: emulator E9, 2026-12-21), starts no prime and opens nothing.
    Test hook: CP_UPDATE_FILE (exists = an update runs)."""
    f = os.environ.get('CP_UPDATE_FILE')
    if f:
        return os.path.exists(f)
    try:
        import cp_app
        return cp_app.update_running()
    except Exception:
        return False


class Service(object):
    def __init__(self, chan, app_dir, data_dir, run=1, usb_root=None, engine_pid=None, poll_s=POLL_S,
                 quiet_s=ENGINE_QUIET_S, warm_dir=None, warm_cmd=None):
        self.chan = chan
        self.app_dir, self.data_dir = app_dir, data_dir
        self.run_no = run
        self.usb_root = usb_root or '/sys/bus/usb/devices'
        self.engine_pid = engine_pid or ENGINE_PID
        self.poll_s = poll_s
        self.log = SvcLog(data_dir)
        self.notes = []
        self.cfg = load_config(app_dir, data_dir, self.notes)
        self.cfg_mtime = config_mtime(data_dir)
        self.watch = PlugWatch(run > 1, quiet_s)
        self.warmer = WarmSupervisor(app_dir, warm_dir or os.environ.get('CP_WARM_DIR') or WARM_DIR,
                                     self.log, warm_cmd=warm_cmd or os.environ.get('CP_WARM_CMD') or None)
        self.tile = TileSupervisor(app_dir, os.environ.get('CP_TILE_DIR') or TILE_DIR, self.log,
                                   os.environ.get('CP_TILE_CMD') or None)
        self.shared = os.environ.get('G80_AUDIO') == '1'       # launcher 1.11.0
        self.quitting = False
        self.retry = None                  # (time, tries left) for a transient busy
        self.play = self.play_sock = None  # [nonce, until]: the tile was tapped
        self.updating = False
        self.power = PowerGate(self.log)
        self.primer = Primer(app_dir, self.log, self.usb_root)

    def maybe_reload_config(self):
        mt = config_mtime(self.data_dir)
        if mt == self.cfg_mtime:
            return
        self.cfg_mtime = mt
        notes = []
        new_cfg = load_config(self.app_dir, self.data_dir, notes)
        old_plug, old_warm = self.cfg['CARPLAY_ON_PLUG'], self.cfg['WARM_AT_BOOT']
        old_tile = self.cfg['MUSIC']
        self.cfg = new_cfg
        for n in notes:
            self.log.add(n)
        if new_cfg['CARPLAY_ON_PLUG'] != old_plug or new_cfg['WARM_AT_BOOT'] != old_warm:
            self.log.add('config reloaded: CARPLAY_ON_PLUG=%d WARM_AT_BOOT=%d' % (
                new_cfg['CARPLAY_ON_PLUG'], new_cfg['WARM_AT_BOOT']))
            if new_cfg['WARM_AT_BOOT'] == 1 and old_warm == 0:
                self.warmer.reset()
        if new_cfg['MUSIC'] != old_tile:
            self.log.add('config reloaded: MUSIC=%d' % new_cfg['MUSIC'])

    def on_other(self, line):
        if line == 'quit':
            self.quitting = True
        elif line == 'rw-revoked':
            self.log.add('the launcher took the write access back')

    def flush(self, force=False):
        now = time.time()
        if not self.log.pending or self.chan.eof or (not force and now < self.log.next_flush):
            return
        if card_update_running():
            return                         # never a remount of the card under a running installer
        got = self.chan.request('rw', ('rw-ok', 'rw-fail'), REQ_TIMEOUT_S, self.on_other)
        ok = got == 'rw-ok' and self.log.write()
        if got == 'rw-ok':
            self.chan.request('ro', ('ro-ok',), REQ_TIMEOUT_S, self.on_other)
        self.log.next_flush = now + (FLUSH_GAP_S if ok else FLUSH_RETRY_S)

    def tell_play(self, now):
        """After a tap: "make CarPlay the car's source and press Play" to the receiver, again and again until it has a
        phone (it does each tap once; without the audio relay it does nothing)."""
        if self.play is None:
            return
        if now > self.play[1]:
            self.play = None
            return
        try:
            if self.play_sock is None:
                self.play_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.play_sock.sendto(('M play %s' % self.play[0]).encode('ascii'), ('127.0.0.1', PORT_KEYS))
        except (IOError, OSError):
            pass

    def ask_open(self, why, driver=False):
        got = self.chan.request('open driver' if driver and self.shared else 'open', ('ok', 'busy', 'refused'), REQ_TIMEOUT_S, self.on_other)
        self.log.add('%s: asked to open CarPlay: %s' % (why, got or 'no answer'))
        if got in ('busy too-soon', 'busy starting'):
            tries = self.retry[1] if self.retry is not None else OPEN_RETRIES
            self.retry = (time.time() + OPEN_RETRY_S, tries - 1) if tries > 0 else None
        else:
            self.retry = None

    def sound(self):
        """A sound switch that needs this service: the tile, and with a launcher that shares the sound out every one."""
        return [k for k in ('MUSIC',) + (('NAVI', 'SIRI') if self.shared else ()) if self.cfg[k] == 1]

    def run(self):
        try:
            return self.serve()
        finally:
            if self.chan.side is not None:
                self.chan.side.close()

    def serve(self):
        on_plug, warm = self.cfg['CARPLAY_ON_PLUG'] == 1, self.cfg['WARM_AT_BOOT'] == 1
        if not on_plug and not warm and not self.sound():
            return 0                       # nothing to do: no line, no write; exit 0 = not restarted
        if self.shared:
            self.chan.side = AudioBridge(self.chan.send, self.log)
        self.log.add('service start %d: CARPLAY_ON_PLUG=%d WARM_AT_BOOT=%d MUSIC=%d' % (
            self.run_no, on_plug, warm, self.cfg['MUSIC']))
        for n in self.notes:
            self.log.add(n)
        if on_plug:
            self.log.add('watching the console port %s for an iPhone (vendor %s)' % (CONSOLE_PORT, PHONE_VENDOR))
        if warm:
            self.log.add('boot warm enabled (rear-display half, y=720)')
        self.flush(force=True)
        while not self.quitting and not self.chan.eof:
            now = time.time()
            self.maybe_reload_config()
            on_plug, warm = self.cfg['CARPLAY_ON_PLUG'] == 1, self.cfg['WARM_AT_BOOT'] == 1
            tile = self.cfg['MUSIC'] == 1
            if not on_plug and not warm and not self.sound():
                self.warmer.stop('disabled')
                self.tile.stop('switched off')
                self.log.add('CARPLAY_ON_PLUG, WARM_AT_BOOT and MUSIC are all 0%s: exiting' % (
                    ', NAVI and SIRI too' if self.shared else ''))
                self.flush(force=True)
                return 0
            eng = engine_alive(self.engine_pid)
            powered = self.power.tick(now) != 'off'
            if self.power.changed is not None and self.power.changed[1] == 'off':
                self.log.add('car off: boot warm released, no auto-start until it is on again')
                self.watch.was, self.watch.restarted = None, False     # an iPhone there at "on" = a plug-in
                self.retry = None
            updating = card_update_running()
            if updating != self.updating:
                self.updating = updating
                self.log.add('a card update is running: paused (no card writes, no prime, no auto-start)'
                             if updating else 'the card update is over: resumed')
            if self.tile.tick(now, tile, powered and (eng or (tile and phone_on_port(self.usb_root))), updating):
                self.retry = None
                self.ask_open('CarPlay tile tapped', driver=True)
                self.play = [str(int(now * 10)), now + TILE_PLAY_S]
            self.tell_play(now)
            self.primer.tick(now)
            if warm and powered and not eng and not updating and not self.primer.tried and not self.primer.running():
                self.primer.start(now)
            self.warmer.tick(now, warm and powered, eng, self.cfg)
            if on_plug and powered and not updating and not self.primer.running():
                present = phone_on_port(self.usb_root)
                ev = self.watch.step(present, eng, now)
                if ev is not None and ev[0] == 'open':
                    self.retry = None
                    self.ask_open(ev[1])
                elif ev is not None:
                    self.log.add(ev[1])
                    if not present:
                        self.retry = None
                if self.retry is not None and present and now >= self.retry[0]:
                    self.ask_open('asking again')
            self.flush()
            end = now + self.poll_s
            while not self.quitting and not self.chan.eof and time.time() < end:
                woken = self.chan.poll(end - time.time(), self.tile.fd())
                while self.chan.lines:
                    self.on_other(self.chan.lines.pop(0))
                if woken:                  # a tap opens CarPlay now, not at the next look
                    time.sleep(0.05)
                    break
        self.tile.stop('quit' if self.quitting else 'launcher gone')     # first: we have 1 s before SIGTERM
        self.warmer.stop('quit' if self.quitting else 'launcher-gone')
        self.log.add('service end (%s)' % ('quit' if self.quitting else 'launcher gone'))
        if not self.chan.eof:
            self.flush(force=True)
        return 0


def main():
    try:
        os.fstat(3)
    except OSError:
        sys.stderr.write('cp_service.py: no launcher socket on fd 3 (the Apps launcher starts it)\n')
        return 2
    sock = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
    os.close(3)
    chan = Chan(sock)
    app_dir = os.environ.get('G80_APP_DIR') or os.path.dirname(HERE)
    data_dir = os.environ.get('G80_DATA_DIR') or ''
    try:
        run = int(os.environ.get('G80_SERVICE_RUN', '1'))
    except ValueError:
        run = 1
    chan.poll(2.0)                         # the launcher's hello (not needed: the run number is in the env)
    while chan.lines:
        line = chan.lines.pop(0)
        if line == 'quit':
            return 0
    svc = Service(chan, app_dir, data_dir, run,
                  usb_root=os.environ.get('CP_USB_ROOT') or None,
                  engine_pid=os.environ.get('CP_ENGINE_PID') or None,
                  poll_s=float(os.environ.get('CP_SVC_POLL') or POLL_S),
                  quiet_s=float(os.environ.get('CP_SVC_QUIET') or ENGINE_QUIET_S))
    return svc.run()


if __name__ == '__main__':
    sys.exit(main())
