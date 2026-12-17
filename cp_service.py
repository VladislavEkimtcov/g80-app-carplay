# -*- coding: utf-8 -*-
"""CarPlay service: the companion process the Apps launcher starts at boot (spec apps/specs/30_launcher.md
section 10, spec 80 section 10).

    started by g80launcher as bin/carplay-service (meego, cwd /, fd 3 = g80svc/1, no window)

It reads CarPlay's options (data/config.txt, a Documents/carplay/config.txt copy wins, cp_proto.parse_config)
and acts on two of them:

* CARPLAY_ON_PLUG=1: watch the console USB port (1-1, docs/47) once a second; when an iPhone (USB vendor
  05ac) appears there, ask the launcher to open CarPlay ("open"). The app does the rest (its own plug
  handling, PLUG_SETTLE, the role switch, AUTO_FG). Not a plug-in: the iPhone coming back on the port while
  the CarPlay engine runs or within ENGINE_QUIET_S after it ended (that is the engine's own switch back to
  host mode, e.g. after "Stop CarPlay"), and an iPhone already there when a crashed service is restarted.
  The launcher never interrupts the owner: another app open, Settings on the screen = "busy", dropped.
* WARM_AT_BOOT=1: NOT SUPPORTED YET (logged once, nothing done; WARM_REASON says why).

Both 0: nothing at all - no line to the launcher, no write - exit 0 (the launcher does not restart a
service that exits 0). The log goes to Documents/carplay/service.log (64 KB + one old file): lines are kept
in memory and written in small batches, each inside an "rw" ... "ro" window from the launcher, so the card
is read-only the rest of the time. Python 2.6 (the head unit) and 3 (host tests).

Test hooks: CP_USB_ROOT (stands in for /sys/bus/usb/devices), CP_ENGINE_PID (the engine's pid file),
CP_SVC_POLL (seconds between looks), CP_SVC_QUIET (ENGINE_QUIET_S).
"""
import errno
import os
import select
import socket
import sys
import time

sys.dont_write_bytecode = True        # never a .pyc on the card (it may be rw for an app right now)
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import cp_proto as P  # noqa: E402

PHONE_VENDOR = '05ac'
CONSOLE_PORT = '1-1'                   # the car's console port (type 17, excursion 1; docs/47)
POLL_S = 1.0
ENGINE_QUIET_S = 10.0
ENGINE_PID = '/tmp/g80carplay/engine.pid'
LOG_CAP = 64 * 1024
LOG_KEEP = 200                         # lines kept in memory while the card cannot be written
FLUSH_GAP_S = 5.0
FLUSH_RETRY_S = 60.0
REQ_TIMEOUT_S = 6.0
OPEN_RETRIES = 2                       # a transient "busy" (too-soon, starting) is asked again 3 s later
OPEN_RETRY_S = 3.0
WARM_REASON = ('not supported yet: the only known way to run the MSVDX decoder (MixVideoDecoderH264 ! '
               'MixVideoSink) draws on the video plane over every screen, even for a hidden window '
               '(docs/38 section 4b), a decode-only pipeline was never measured on the car, and the decoder '
               'is started as root by the engine; nothing was done')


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


def pid_alive(pid):
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        return e.errno == errno.EPERM      # the engine runs as root


def engine_alive(path):
    try:
        v = open(path).read().strip()
    except (IOError, OSError):
        return False
    return v.isdigit() and pid_alive(int(v))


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


class Chan(object):
    """g80svc/1 on fd 3: lines in, one request at a time."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b''
        self.lines = []
        self.eof = False

    def send(self, line):
        try:
            self.sock.sendall((line + '\n').encode('ascii', 'replace'))
        except socket.error:
            self.eof = True

    def poll(self, timeout):
        if self.eof:
            time.sleep(min(timeout, 0.2))
            return
        try:
            r = select.select([self.sock], [], [], max(0.0, timeout))[0]
        except select.error:
            return
        if not r:
            return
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


class Service(object):
    def __init__(self, chan, app_dir, data_dir, run=1, usb_root=None, engine_pid=None, poll_s=POLL_S,
                 quiet_s=ENGINE_QUIET_S):
        self.chan = chan
        self.app_dir, self.data_dir = app_dir, data_dir
        self.run_no = run
        self.usb_root = usb_root or '/sys/bus/usb/devices'
        self.engine_pid = engine_pid or ENGINE_PID
        self.poll_s = poll_s
        self.log = SvcLog(data_dir)
        self.notes = []
        self.cfg = load_config(app_dir, data_dir, self.notes)
        self.watch = PlugWatch(run > 1, quiet_s)
        self.quitting = False
        self.retry = None                  # (time, tries left) for a transient busy

    def on_other(self, line):
        if line == 'quit':
            self.quitting = True
        elif line == 'rw-revoked':
            self.log.add('the launcher took the write access back')

    def flush(self, force=False):
        now = time.time()
        if not self.log.pending or self.chan.eof or (not force and now < self.log.next_flush):
            return
        got = self.chan.request('rw', ('rw-ok', 'rw-fail'), REQ_TIMEOUT_S, self.on_other)
        ok = got == 'rw-ok' and self.log.write()
        if got == 'rw-ok':
            self.chan.request('ro', ('ro-ok',), REQ_TIMEOUT_S, self.on_other)
        self.log.next_flush = now + (FLUSH_GAP_S if ok else FLUSH_RETRY_S)

    def ask_open(self, why):
        got = self.chan.request('open', ('ok', 'busy', 'refused'), REQ_TIMEOUT_S, self.on_other)
        self.log.add('%s: asked to open CarPlay: %s' % (why, got or 'no answer'))
        if got in ('busy too-soon', 'busy starting'):
            tries = self.retry[1] if self.retry is not None else OPEN_RETRIES
            self.retry = (time.time() + OPEN_RETRY_S, tries - 1) if tries > 0 else None
        else:
            self.retry = None

    def run(self):
        on_plug, warm = self.cfg['CARPLAY_ON_PLUG'] == 1, self.cfg['WARM_AT_BOOT'] == 1
        if not on_plug and not warm:
            return 0                       # nothing to do: no line, no write; exit 0 = not restarted
        self.log.add('service start %d: CARPLAY_ON_PLUG=%d WARM_AT_BOOT=%d' % (self.run_no, on_plug, warm))
        for n in self.notes:
            self.log.add(n)
        if warm and self.run_no == 1:
            self.log.add('WARM_AT_BOOT: ' + WARM_REASON)
        if not on_plug:
            self.flush(force=True)
            return 0
        self.log.add('watching the console port %s for an iPhone (vendor %s)' % (CONSOLE_PORT, PHONE_VENDOR))
        self.flush(force=True)
        while not self.quitting and not self.chan.eof:
            now = time.time()
            present = phone_on_port(self.usb_root)
            ev = self.watch.step(present, engine_alive(self.engine_pid), now)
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
                self.chan.poll(end - time.time())
                while self.chan.lines:
                    self.on_other(self.chan.lines.pop(0))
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
