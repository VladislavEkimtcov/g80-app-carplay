# -*- coding: utf-8 -*-
"""CarPlay engine: the root half of the CarPlay cartridge app (spec apps/specs/80_carplay.md section 4).

    cp_engine.py <app-dir> <data-dir> <wid> <width> <height>

Started by cp_root.sh (as root, from a RAM copy under /tmp/g80carplay/run.<pid>/) for cp_app.py, which
talks to it over stdin/stdout, one line per message (cp_proto.parse_app_line / parse_engine_line).
It runs the excursion 15 card's proven CarPlay chain unchanged - receiver x15_live.py (iAP2, pairing,
RTSP, native data plane cpstream), roleswitch.py (USB role switch) - and the hosted viewer cp_view.py
(the card's viewer classes, drawn inside the launcher's app window). What the card's AppUpgrade did as a
bash supervisor is done here as a non-blocking loop (5 ticks a second), so 'bg' always reaches the
viewer at once (docs/34 section 4.3: minimize never waits on a child):

  idle -> (iPhone on the bus, PLUG_SETTLE s) -> session: viewer + receiver side by side (OVERLAP=1),
  pre-warm (only when in front; ends on PREWARM_PICS decoded pictures), PREWARM_SETTLE, role switch as
  soon as the pre-warm is done and the receiver is ready (docs/38 section 2) -> supervise -> teardown in
  the card's order (receiver stopped, ncm0 down, THEN the switch back to host; the reverse once rebooted
  the head unit) -> ended (until unplug / Start) -> idle ...

stdin EOF (cp_app.py gone: closed, crashed, card pulled) = quit: the session is torn down the same way.
Nothing is written to the head unit's flash. Lifecycle lines only go to <data-dir>/carplay.log (256 KB
x 2), with a 'startup:' timing line per session (cp_proto.StartupTimes, docs/38 section 3); REPORT=1
keeps the receiver's report of each session in <data-dir>/reports/ (last 3).
Test hooks (host tests only): CP_FAKE_BIN (fake receiver / role switch / viewer scripts), CP_USB_ROOT,
CP_NET_ROOT, CP_IFCONFIG, CP_RUN_DIR, CP_NO_VIEW.
"""
import errno
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_PLAT = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
SRC_DIRS = [HERE, os.path.join(HERE, 'lib'), os.path.join(_PLAT, 'sdk', 'python', 'g80guide')]
for _p in SRC_DIRS:
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import cp_proto as P  # noqa: E402
import x15_common as common  # noqa: E402

try:
    import Queue as queue        # Python 2.6 (head unit)
except ImportError:              # Python 3 (host tests)
    import queue

TICK = 0.2
HOLD = 86400                     # "unlimited": every deadline of the chain keeps working (card: NORMAL_HOLD=0)
PORT_TOUCH = 47024               # not the card's 47014/47015: the two never share a port
PORT_KEYS = 47025
LOG_CAP = 256 * 1024
X15_CARD_PID = os.environ.get('CP_X15_PID') or '/tmp/g80x15.pid'     # the excursion 15 card's run lock
# an early-started receiver waits 30 s for the gadget tty: the role switch must come within 15 s of its
# start (CP_TEST_RX_FRESH: host tests only)
RX_FRESH_S = float(os.environ.get('CP_TEST_RX_FRESH') or 15.0)


def find_file(name):
    """A shipped file: next to us in the RAM copy, else in the source tree (host tests)."""
    for d in SRC_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return os.path.join(HERE, name)


def pid_alive(pid):
    if pid <= 1:                       # 0 would signal our own process group: "alive"
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        return e.errno == errno.EPERM


def read_pid(path):
    try:
        v = open(path).read().strip()
        return int(v) if v.isdigit() and int(v) > 1 else 0
    except Exception:
        return 0


def touch(path):
    try:
        open(path, 'a').close()
    except Exception:
        pass


GUARD_S = 30
GUARD_CAP = 256 * 1024
GUARD_FREE = 3 * 1024 * 1024


def tmp_files(dirs):
    """[(folder, size, path)] of the regular files under dirs (no links, no FIFOs)."""
    out = []
    for top in dirs:
        for d, _subs, names in os.walk(top):
            for n in names:
                p = os.path.join(d, n)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    out.append((d, st.st_size, p))
    return out


def read_results(path):
    """roleswitch.py's 'RESULT key=value' lines (its --log file) as a dict of strings."""
    out = {}
    try:
        for line in open(path).read().splitlines():
            i = line.find('RESULT ')
            if i >= 0:
                k, _, v = line[i + 7:].partition('=')
                out[k.strip()] = v.strip()
    except Exception:
        pass
    return out


def otg_mode():
    """The console port's role ('host' / 'device'), '' when unknown (roleswitch.otg_mode_path)."""
    import glob
    for pat in ('/sys/bus/spi/devices/*/otg_mode', '/sys/devices/pci*/*/*/otg_mode',
                '/sys/devices/pci*/*/*/*/otg_mode', '/sys/devices/pci*/*/*/*/*/otg_mode'):
        for h in glob.glob(pat):
            try:
                return open(h).read().strip()
            except Exception:
                pass
    return ''


KERNEL_RE = ('front USB mode', 'pch_udc', 'iap2', 'ncm0', 'Oops', 'BUG:', 'panic', 'blocked for more',
             'syslogd', 'ucs', 'UCS', 'otg', 'Kernel command line', 'watchdog', 'usb 1-1')


def kernel_lines(text, keep=KERNEL_RE):
    return [l for l in text.splitlines() if any([k in l for k in keep])]


class Log(object):
    """Lifecycle lines on the card, 256 KB x 2. Never raises (a read-only or pulled card just loses them)."""

    def __init__(self, path):
        self.path = path

    def __call__(self, msg):
        if not self.path:
            return
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > LOG_CAP:
                os.rename(self.path, self.path + '.1')
            f = open(self.path, 'a')
            f.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
            f.close()
        except Exception:
            pass


class Proc(object):
    """A child we start and never wait for synchronously (poll only)."""

    def __init__(self, name, cmd, env, stdin=None, stdout=None, log=None):
        self.name = name
        self.p = None
        self.asked = False
        out = stdout
        try:
            if out is None:
                out = open(os.devnull, 'w')
            self.p = subprocess.Popen(cmd, env=env, stdin=stdin, stdout=out, stderr=subprocess.STDOUT,
                                      close_fds=True)
            if log:
                log('%s: pid %d' % (name, self.p.pid))
        except Exception as e:
            if log:
                log('%s: could not start: %r' % (name, e))

    def alive(self):
        return self.p is not None and self.p.poll() is None

    def pid(self):
        return self.p.pid if self.p is not None else 0

    def signal(self, sig):
        if self.alive():
            try:
                os.kill(self.p.pid, sig)
            except OSError:
                pass

    def send(self, line):
        """A line on the child's stdin (viewer commands). False when it cannot take it."""
        if not self.alive() or self.p.stdin is None:
            return False
        try:
            self.p.stdin.write((line + '\n').encode('ascii'))
            self.p.stdin.flush()
            return True
        except Exception:
            return False


# ------------------------------------------------------------------ one session
class Session(object):
    """One CarPlay session as a step machine (step() is called every tick; nothing in it blocks)."""
    TEARDOWN = ('rx_stop', 'quiesce', 'switch_back', 'host_force', 'viewer_stop', 'over')

    def __init__(self, eng, now):
        self.e = eng
        self.t0 = now
        self.step_name = 'start'
        self.until = None
        self.rx = self.rs = None
        self.exit_reason = None
        self.video = False
        self.ncm_up = False
        self.done = False
        self.phone_lost = False
        self.prewarm = False
        self.pw = None                   # (viewer pre-warm state, decoded pictures counted, s): Excursion 25
        self.pw_clip = None
        self.view_restarts = 0
        self.view_t = now                # its last restart
        self.rx_t = None                 # when the receiver was started
        self.overlapped = False          # the receiver was started with the viewer (OVERLAP=1)
        self.rx_retried = False
        self.times = P.StartupTimes(eng.core.plug_at if eng.core is not None else None, now, eng.fg)
        self.timing_logged = False
        self.rs_result = {}
        self.video_t = None
        self.rides = 0                   # RIDE_OUT: lost links ridden out in this session
        self.ride_t = None               # when the current ride-out began (or its marker was first seen)
        self.ride_pause_until = 0.0
        self.ra_fails = 0                # re-acquires in a row that gave no picture (they space out)
        self.lost_seen = None            # when <tmp>/link_lost was first seen with the receiver still ending
        # persistent ride-out (owner 2026-12-21: "do not give up the port at all, focus on reconnecting"):
        # None | 'device' (port kept in CarPlay mode, receivers restarted) | 'rx_pause' | 'ra_stop' |
        # 'ra_back' (switch back to host for a re-acquire) | 'ra_host' | 'ra_wait' (host mode: wait for
        # the iPhone as a device, power-cycle the port while it stays away) | 'ra_go' (role switch again)
        self.ride_phase = None
        self.ride_phase_until = None
        self.ra_n = 0                    # re-acquires in this session
        self.ra_present_t = None         # the iPhone seen on the host bus since
        self.ra_host_t = None            # host mode since (re-acquire)
        self.ra_cycles = 0               # port power cycles in this re-acquire
        self.ra_next_cycle = None
        self.ra_stick_logged = False

    # -- helpers
    def log(self, msg):
        self.e.log('session: ' + msg)

    def request_exit(self, reason):
        # the bad cable guard: an engine-side link failure goes straight to the reconnect, never through
        # <tmp>/exit_request (the viewer closes on that file, and with it the warm decoder)
        if self.ride_takeover(time.time(), reason):
            return
        if common.request_exit(self.e.t, reason, 'engine'):
            self.log('exit requested: %s' % reason)

    def exit_file(self):
        return os.path.exists(os.path.join(self.e.t, 'exit_request'))

    def _goto(self, name, until=None):
        self.step_name = name
        self.until = until

    def start_rx(self, now):
        self.rx = self.e.start_receiver()
        self.rx_t = now
        self.times.mark('rx_start', now)

    def log_timing(self, extra=''):
        self.log(self.times.line(extra))

    def observe(self, now):
        """Every tick of a session: note when each startup stage is first reached (the timing line)."""
        t = self.times
        if 'picture' not in t.at and ('decoder' not in t.at or 'viewer' not in t.at):
            vs = common.read_kv(os.path.join(self.e.t, 'view_status'))
            if vs:
                t.mark('viewer', now)
            if vs.get('decoder_pid'):
                t.mark('decoder', now)
        if self.rx is not None and 'st_session' not in t.at:
            st = common.read_kv(self.e.status_path)
            w = st.get('state', '')
            if w in ('waiting', 'session'):
                t.mark('st_' + w, now)
        if not self.e.sim and 'switch' in t.at:
            t.carrier(self.e.carrier(), now)

    # -- the steps
    def step(self, now):
        s = self.step_name
        if s == 'start':
            self.e.prepare_tmp()
            boot_warm = self.e.consume_boot_warm()
            if boot_warm == 'warm':
                self.log('pre-warm: chip already warmed at boot (out of sight), released; skipping pre-warm clip')
                self.times.mark('prewarm', now)
                self.prewarm = False
            else:
                if boot_warm == 'released':
                    self.log('pre-warm: boot pre-warm was still starting; released, running normal pre-warm')
                self.prewarm = self.e.cfg['PREWARM'] == 1 and self.e.fg and not self.e.sim
            self.e.start_viewer(prewarm=self.prewarm)
            if self.prewarm and self.e.cfg['OVERLAP'] == 1:
                # its Python start and the chip certificate read are paid during the pre-warm; it only
                # waits for the gadget tty until the role switch (docs/38 section 2.3)
                self.overlapped = True
                self.start_rx(now)
            if self.prewarm:
                self.log('pre-warm: the decoder starts before the role switch%s' % (
                    ' (receiver started alongside)' if self.overlapped else ''))
                self._goto('prewarm', now + self.e.cfg['PREWARM_SECS'] + 40)
            else:
                self._goto('receiver')
            return
        if s not in self.TEARDOWN:
            self.observe(now)
        if self.exit_file() and s not in self.TEARDOWN:
            if self.ride_takeover(now, common.exit_reason(self.e.t) or 'exit'):
                return
            self.exit_reason = common.exit_reason(self.e.t) or 'exit'
            self.log('exit: %s at %.0f s' % (self.exit_reason, now - self.t0))
            self._goto('rx_stop', now + 10)
            return
        if s == 'prewarm':
            vs = common.read_kv(os.path.join(self.e.t, 'view_status'))
            if vs.get('prewarm') == 'done' or now >= self.until or not self.e.viewer_alive():
                self.log('pre-warm %s (%s) after %.1f s, %s decoded pictures counted' % (
                    vs.get('prewarm', 'none'), vs.get('rung', ''), now - self.t0, vs.get('pw_pics') or 'no'))
                self.pw = (vs.get('prewarm', 'none'), vs.get('pw_pics') or '0', now - self.t0)
                self.times.mark('prewarm', now)
                self._goto('prewarm_settle', now + self.e.cfg['PREWARM_SETTLE'])
            return
        if s == 'prewarm_settle':
            if now < self.until:
                return
            if not self.e.sim and not self.e.phone_present():
                if not self.phone_lost:
                    self.phone_lost = True
                    self.log('the iPhone left the bus after the decoder start (H1 evidence); waiting 10 s')
                    self.until = now + 10
                    return
                self.request_exit('phone-lost-in-prewarm')
                return
            self._goto('receiver')
            return
        if s == 'receiver':
            if self.rx is not None and (not self.rx.alive() or now - self.rx_t > RX_FRESH_S):
                # an early receiver that died or waited too long (a slow pre-warm): start a fresh one, so
                # its 30 s wait for the gadget tty starts now (the serial order of the excursion 15 card)
                self.log('receiver started %.0f s ago is %s: starting a fresh one' % (
                    now - self.rx_t, 'gone' if not self.rx.alive() else 'stale'))
                self.e.stop_early_receiver(self.rx)
                self.rx = None
                self.overlapped = False
                self._goto('rx_pause', now + 2)          # the chip fails a quick second certificate read
                return
            if self.rx is None:
                self.start_rx(now)
            self._goto('ready', max(self.rx_t + 20, now + 2))
            return
        if s == 'rx_pause':
            if now >= self.until:
                self._goto('receiver')
            return
        if s == 'ready':
            ready = ''
            try:
                ready = open(os.path.join(self.e.t, 'ready')).read().strip()
            except Exception:
                pass
            if self.e.sim:
                ready = 'ok'
            if ready == 'ok':
                self.times.mark('rx_ready', now)
                self.rs = self.e.start_roleswitch()
                self.times.mark('switch', now)
                self._goto('run')
            elif self.overlapped and not self.rx_retried and ready == 'nocert':
                # the early read may have met the car's own iPod check on the chip: once more, serially
                self.rx_retried = True
                self.log('receiver started early could not read the chip certificate: once more in 2 s')
                self.e.stop_early_receiver(self.rx)
                self.rx = None
                self.overlapped = False
                try:
                    os.remove(os.path.join(self.e.t, 'ready'))
                except OSError:
                    pass
                self._goto('rx_pause', now + 2)
            elif ready or now >= self.until or not self.rx.alive():
                self.log('receiver ready: %r (no chip certificate: no role switch)' % (ready or 'no answer'))
                self.request_exit('no-certificate' if ready == 'nocert' else 'receiver-died')
            return
        if s == 'run':
            self.supervise(now)
            return
        # -- teardown, in the card's order (AppUpgrade do_exit / quiesce)
        if s == 'rx_stop':
            if not self.timing_logged:
                self.timing_logged = True
                self.log_timing('end %s' % (self.exit_reason or ''))
            if self.rx is not None and self.rx.alive() and now < self.until:
                return
            if self.rx is not None and self.rx.alive():
                self.log('receiver did not end in 10 s: kill -9')
                self.rx.signal(signal.SIGKILL)
            self._goto('quiesce')
            return
        if s == 'quiesce':
            self.e.ifconfig_down()
            self.log('before the switch back: receiver stopped, ncm0 down')
            self.e.sync()
            touch(os.path.join(self.e.t, 'switch_back'))
            self._goto('switch_back', now + max(60, self.e.cfg['PORT_QUIET_MAX'] + 40))
            return
        if s == 'switch_back':
            if self.rs is None and not self.e.sim and self.ride_phase is not None and otg_mode() == 'device':
                self.log('the port is in device mode with no role switch running: handed back after the session')
                self.e.port_device_t = now
            if self.rs is not None and self.rs.alive():
                if now < self.until:
                    return
                self.log('role switch did not end after the switch-back request: forcing host mode')
                self.rs.signal(signal.SIGKILL)
                self.e.force_host()
                self._goto('host_force', now + 30)
                return
            self.rs_result = read_results(os.path.join(self.e.out, 'roleswitch', 'session.txt'))
            r = self.rs_result
            if r:
                self.log('switch back: quiet %s after %s s (last window %s irqs), %s, phone back %s %s' % (
                    r.get('quiet', '-'), r.get('quiet_waited', '-'), r.get('quiet_irqs', '-'),
                    'LEFT IN DEVICE MODE' if r.get('left_device') == 'True' else 'host %s' % r.get('restored_host', '-'),
                    r.get('phone_back_as_device', '-'), r.get('phone_back_s', '')))
            self._goto('viewer_stop', now + 5)
            return
        if s == 'host_force':
            if self.e.host_proc is not None and self.e.host_proc.alive() and now < self.until:
                return
            self._goto('viewer_stop', now + 5)
            return
        if s == 'viewer_stop':
            self.e.stop_viewer(now, final=True)
            if self.e.viewer_alive() and now < self.until:
                return
            self.e.kill_viewer()
            self._goto('over')
            return
        if s == 'over':
            self.done = True

    # link failures the bad cable guard (RIDE_OUT=1) turns into a reconnect instead of the end; the owner's
    # own ends (Stop CarPlay, app closed, ACC off, the phone's TEARDOWN) are never in it
    PERSIST_REASONS = ('link-lost', 'phone-silent', 'receiver-died', 'roleswitch-ended', 'no-certificate')
    # s in host mode with no iPhone before each port power cycle (CP_TEST_RA_BACKOFF: host tests only)
    RA_CYCLE_BACKOFF = tuple([float(x) for x in (os.environ.get('CP_TEST_RA_BACKOFF') or '10,30,60,120,300').split(',')])

    def _clear_markers(self, *names):
        import glob
        for n in names:
            for path in glob.glob(os.path.join(self.e.t, n)):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _ride_phase(self, phase, until=None):
        self.ride_phase, self.ride_phase_until = phase, until

    def ride_takeover(self, now, reason):
        """RIDE_OUT=1: an exit asked for by a link failure after the first role switch becomes a reconnect
        (the session, the viewer and its warm decoder stay). True when taken over."""
        e = self.e
        if e.cfg['RIDE_OUT'] != 1 or reason not in self.PERSIST_REASONS or 'switch' not in self.times.at:
            return False
        self._clear_markers('exit_request', 'exit_request.*', 'ready', 'link_lost')
        self._ride_lost(now, reason)
        return True

    def _ride_lost(self, now, why):
        e = self.e
        self.rides += 1
        self.ride_t = now
        self.video, self.ncm_up = False, False
        self.lost_seen = None
        e.set_word('connecting')
        if self.rs is not None and self.rs.alive():
            self.log('ride out %d (%s): port kept in CarPlay mode for %d s, a fresh receiver waits for the iPhone'
                     % (self.rides, why, e.cfg['RIDE_OUT_SECS']))
            self._ride_phase('device_rx_end', now + 10)
        else:
            self.log('ride out %d (%s): no role switch running: re-acquiring the iPhone in host mode' % (self.rides, why))
            if self.rs is not None:
                self.rs_result = read_results(os.path.join(e.out, 'roleswitch', 'session.txt'))
            self.rs = None
            self._reacquire_host(now)

    def _start_ride_rx(self, now):
        self._clear_markers('ready', 'link_lost')
        self.rx = self.e.start_receiver()
        self.rx_t = now

    def _reacquire_host(self, now):
        """The port must be in host mode to see the iPhone again: hand it back if it is not."""
        e = self.e
        if not e.sim and otg_mode() == 'device':
            e.start_port('host', now)
            self._ride_phase('ra_host', now + 70)
        else:
            self._ra_wait(now)

    def _ra_wait(self, now):
        if self.ride_phase == 'ra_go':
            self.ra_fails += 1
        self.ra_n += 1
        self.ra_present_t = None
        self.ra_host_t = now
        self.ra_cycles = 0
        self.ra_next_cycle = now + self.RA_CYCLE_BACKOFF[0]
        self.ra_stick_logged = False
        self.log('re-acquire %d: host mode, waiting for the iPhone on the bus' % self.ra_n)
        # a moment before the first look (the port settles); attempts that failed space out (chip reads)
        self._ride_phase('ra_wait', now + min(3 + 5 * self.ra_fails, 30))

    def ride(self, now):
        """The bad cable guard (RIDE_OUT=1). Owner 2026-12-16: ride out a bad cable; 2026-12-21: "WAY more
        persistent, do not give up the port at all, focus on re-establishing the connection".
        1. Link lost: the role switch keeps the port in CarPlay mode, the viewer keeps its warm decoder, and
           a fresh receiver waits for the iPhone, restarted as often as it ends (car 2026-12-16: the phone
           configured the gadget again by itself 13 s after a drop). No limit on the number of drops.
        2. Not back in RIDE_OUT_SECS: re-acquire. Switch back to host mode (the quiet gate as always), wait
           for the iPhone as a USB device, then the role switch again at once (the viewer still kept).
        3. The iPhone does not show up in host mode (it can stay a USB host after a lost link: docs/47 2):
           power-cycle the port (UCS, car-proven in Excursion 19) after 10, 30, 60, 120 s, then every 5 min;
           never while another USB device (a stick) is on the console port.
        It ends only the owner's way (Stop CarPlay, the app closed, ACC off) or by the phone's TEARDOWN.
        True while it owns the tick."""
        e = self.e
        lost = os.path.join(e.t, 'link_lost')
        if os.path.exists(lost) and self.ride_phase in (None, 'device', 'ra_go'):
            if self.rx is not None and self.rx.alive():
                if self.lost_seen is None:
                    self.lost_seen = now
                if now - self.lost_seen > 10:
                    self.log('ride out: the receiver did not end in 10 s: kill -9')
                    self.rx.signal(signal.SIGKILL)
                return True
            why = 'link-lost'
            try:
                why = (open(lost).read().split() + ['', 'link-lost'])[1] or 'link-lost'
            except Exception:
                pass
            self._clear_markers('link_lost', 'ready')
            self._ride_lost(now, why)
            return True
        ph = self.ride_phase
        if ph is None:
            return False
        if ph == 'ra_go':
            if self.video:
                self.log('ride out %d: picture back %.1f s after the link was lost (re-acquire %d)' % (
                    self.rides, now - self.ride_t, self.ra_n))
                self.ra_fails = 0
                self._ride_phase(None)
            return False
        if ph == 'device_rx_end':
            if self.rx is not None and self.rx.alive():
                if now < self.ride_phase_until:
                    return True
                self.log('ride out: the receiver did not end in 10 s: kill -9')
                self.rx.signal(signal.SIGKILL)
            self._start_ride_rx(now)
            self._ride_phase('device', now + e.cfg['RIDE_OUT_SECS'])
            return True
        if ph == 'device':
            if self.video:
                self.log('ride out %d: picture back %.1f s after the link was lost' % (self.rides, now - self.ride_t))
                self._ride_phase(None)
                return False
            if now >= self.ride_phase_until:
                self.log('ride out %d: the iPhone did not come back in %d s in CarPlay mode: re-acquiring it' % (
                    self.rides, e.cfg['RIDE_OUT_SECS']))
                self._ride_phase('ra_stop')
                return True
            ready = ''
            try:
                ready = open(os.path.join(e.t, 'ready')).read().strip()
            except Exception:
                pass
            if self.rx is not None and self.rx.alive() and ready != 'nocert':
                return False                       # supervise() watches for the picture (status 'video')
            if self.rx is None or not self.rx.alive() or ready == 'nocert':
                if self.rx is not None and self.rx.alive():
                    self.rx.signal(signal.SIGKILL)
                self.log('ride out %d: the receiver %s: a fresh one in 3 s' % (
                    self.rides, 'has no chip certificate' if ready == 'nocert' else 'ended'))
                self.ride_pause_until = now + 3            # the chip fails a quick second certificate read
                self.ride_phase = 'rx_pause'
            return True
        if ph == 'rx_pause':
            if now >= self.ride_pause_until:
                self._start_ride_rx(now)
                self.ride_phase = 'device'                 # the window is not renewed
            return True
        if ph == 'ra_stop':
            if self.rx is not None and self.rx.alive():
                self.rx.signal(signal.SIGKILL)
            self.rx = None
            e.ifconfig_down()
            e.sync()
            if self.rs is not None and self.rs.alive():
                touch(os.path.join(e.t, 'switch_back'))
                self._ride_phase('ra_back', now + max(60, e.cfg['PORT_QUIET_MAX'] + 40))
            else:
                self.rs = None
                self._reacquire_host(now)
            return True
        if ph == 'ra_back':
            if self.rs is not None and self.rs.alive():
                if now < self.ride_phase_until:
                    return True
                self.log('re-acquire: the role switch did not end after the switch-back request: forcing host mode')
                self.rs.signal(signal.SIGKILL)
                self.rs = None
                e.force_host()
                self._ride_phase('ra_host', now + 30)
                return True
            r = read_results(os.path.join(e.out, 'roleswitch', 'session.txt'))
            self.rs = None
            self._clear_markers('switch_back')
            self.log('re-acquire: switch back: quiet %s after %s s, %s' % (
                r.get('quiet', '-'), r.get('quiet_waited', '-'),
                'LEFT IN DEVICE MODE' if r.get('left_device') == 'True' else 'host %s' % r.get('restored_host', '-')))
            if r.get('left_device') == 'True':
                # the line is still busy: the iPhone is probably still talking to the gadget, so give it
                # another CarPlay-mode window first (the port is still ours)
                self._start_ride_rx(now)
                self._ride_phase('device', now + e.cfg['RIDE_OUT_SECS'])
                self.log('re-acquire: the link is busy: another %d s in CarPlay mode' % e.cfg['RIDE_OUT_SECS'])
                return True
            self._ra_wait(now)
            return True
        if ph == 'ra_host':
            busy = e.port_busy() or (e.host_proc is not None and e.host_proc.alive())
            if busy and now < self.ride_phase_until:
                return True
            if not e.sim and otg_mode() == 'device':
                self.log('re-acquire: the port is still in device mode (busy line): another %d s in CarPlay mode'
                         % e.cfg['RIDE_OUT_SECS'])
                self._start_ride_rx(now)
                self._ride_phase('device', now + e.cfg['RIDE_OUT_SECS'])
                return True
            self._ra_wait(now)
            return True
        if ph == 'ra_wait':
            if now < self.ride_phase_until:
                return True
            if e.phone_present():
                if self.ra_present_t is None:
                    self.ra_present_t = now
                    self.log('re-acquire %d: the iPhone is on the bus %.1f s after host mode' % (
                        self.ra_n, now - self.ra_host_t))
                if now - self.ra_present_t < e.cfg['PLUG_SETTLE'] or e.port_busy():
                    return True                    # the car's own iPod check first, as after a plug-in
                self._clear_markers('ready', 'link_lost', 'switch_back')
                self.rx, self.rs = None, None
                self.overlapped, self.rx_retried = False, False
                self._ride_phase('ra_go')
                e.set_word('connecting')
                self._goto('receiver')
                return True
            self.ra_present_t = None
            if e.sim or e.port_busy() or now < self.ra_next_cycle:
                return True
            if e.console_foreign():
                if not self.ra_stick_logged:
                    self.ra_stick_logged = True
                    self.log('re-acquire %d: another USB device is on the console port: no power cycle' % self.ra_n)
                return True
            self.ra_cycles += 1
            self.log('re-acquire %d: no iPhone %.0f s after host mode: power-cycling the port (%d)' % (
                self.ra_n, now - self.ra_host_t, self.ra_cycles))
            e.start_port('cycle', now)
            self.ra_next_cycle = now + self.RA_CYCLE_BACKOFF[min(self.ra_cycles, len(self.RA_CYCLE_BACKOFF) - 1)]
            if self.ra_cycles >= 2:
                e.set_word('replug')
            return True
        return False

    def supervise(self, now):
        e = self.e
        if self.ride(now):
            return
        if not self.rx.alive():
            self.request_exit('receiver-died')
            return
        if self.rs is not None and not self.rs.alive():
            self.request_exit('roleswitch-ended')
            return
        if not self.ncm_up and not e.sim and os.path.isdir(os.path.join(e.net_root, 'ncm0')):
            self.ncm_up = True
            self.times.mark('ncm', now)
            e.run_quiet([e.ifconfig, 'ncm0', 'up'])
        if self.view_restarts and e.viewer_alive() and now - self.view_t > 60:
            self.view_restarts = 0           # three in a row are the limit, not three in a whole drive
        if e.fg and not e.viewer_alive():
            if self.view_restarts < 3:
                self.view_restarts += 1
                self.view_t = now
                self.log('viewer gone while in front: restart %d' % self.view_restarts)
                e.start_viewer(prewarm=False)
        st = common.read_kv(e.status_path)
        if st.get('state') == 'video' and not self.video:
            self.video = True
            self.video_t = now
            if 'picture' not in self.times.at:
                self.log('first picture %.0f s after the start' % (now - self.t0))
                self.times.mark('picture', now)
                self.log_timing()
            e.say('video')
            e.set_word('live')


# ------------------------------------------------------------------ the Excursion 19 test run (docs/47 section 4)
class Trial(object):
    """Once per card (TRIAL=1): 15 s after the first picture in front, restart CarPlay the way a quit does
    (live link, the quiet gate before the switch back: the 2026-12-09 reboot), then once more with a power
    cycle of the port, each time until the picture is back. Nothing for the owner to do; steps from
    cp_proto.TRIAL_STEPS on the app screen and over the viewer (<tmp>/note); every step ends by itself.
    Result: Documents/carplay/trial/x19_<time>.txt (+ DONE). A test interrupted by a reboot is reported
    at the next start and not repeated."""

    LIVE_BEFORE = float(os.environ.get('CP_TEST_TRIAL_LIVE') or 15.0)    # env: host tests only

    def __init__(self, eng):
        self.e = eng
        self.dir = os.path.join(eng.data_dir, 'trial')
        self.i = -1                     # -1 waiting, then TRIAL_STEPS index; None = finished / off
        self.t_step = None
        self.lines = []
        self.notes = {}
        self.asked = False
        self.t_bg = None
        try:
            if not os.path.isdir(self.dir):
                os.makedirs(self.dir)
        except OSError:
            pass
        if os.path.exists(os.path.join(self.dir, 'DONE')):
            self.i = None
            return
        if os.path.exists(os.path.join(self.dir, 'STARTED')):
            started = ''
            try:
                started = open(os.path.join(self.dir, 'STARTED')).read().strip()
            except Exception:
                pass
            self.add('the test run started at %s did not finish: the unit restarted during it' % started)
            self.finish('interrupted (unit restart)')
            return
        eng.log('test run (Excursion 19) armed: starts 15 s after the first picture in front')

    def add(self, msg):
        self.lines.append('%s %s' % (time.strftime('%H:%M:%S'), msg))
        self.e.log('test: %s' % msg)

    def active(self):
        return self.i is not None and self.i >= 0

    def text(self, now):
        sid, _, secs = P.TRIAL_STEPS[self.i]
        return P.trial_text(self.i, secs - (now - self.t_step))

    def note(self, kind, res):
        self.notes.setdefault(kind, []).append(res)
        if self.active():
            self.add('%s: %s' % (kind, ', '.join(['%s=%s' % (k, res[k]) for k in sorted(res)])))

    def go(self, i, now):
        self.i, self.t_step, self.asked, self.t_bg = i, now, False, None
        self.add('step %d of %d: %s' % (i + 1, len(P.TRIAL_STEPS), P.TRIAL_STEPS[i][0]))

    def write_note(self):
        p = os.path.join(self.e.t, 'note')
        try:
            if self.active():
                txt = self.text(time.time()).replace('|', '\n')
                common.write_atomic(p, txt + '\n')
            elif os.path.exists(p):
                os.remove(p)
        except Exception:
            pass

    def tick(self, now):
        if self.i is None:
            return
        e = self.e
        s = e.sess
        if self.i == -1:
            if s is not None and s.video and s.video_t is not None and e.fg and now - s.video_t >= self.LIVE_BEFORE \
                    and s.step_name == 'run':
                try:
                    open(os.path.join(self.dir, 'STARTED'), 'w').write(time.strftime('%Y-%m-%d %H:%M:%S') + '\n')
                    e.sync()
                except Exception:
                    pass
                self.go(0, now)
            return
        sid, _, secs = P.TRIAL_STEPS[self.i]
        over = now - self.t_step >= secs
        if sid == 'intro':
            if over:
                self.go(1, now)
        elif sid in ('restart', 'cycle'):
            if not self.asked:
                self.asked = True
                if s is not None and s.step_name == 'run':
                    self.add('%s: ending the live session (switch back with the quiet gate)' % sid)
                    s.request_exit('trial-' + sid)
                else:
                    self.add('%s: no live session to end' % sid)
            back = s is not None and s.video and s.video_t is not None and s.video_t > self.t_step
            if back:
                self.add('%s: OK, picture back %.0f s after the step start' % (sid, s.video_t - self.t_step))
                self.go(self.i + 1, now)
            elif over:
                self.add('%s: timeout - no picture within %d s' % (sid, secs))
                self.go(self.i + 1, now)
        elif sid == 'park':
            # Test 3 (docs/47 section 5): HOME parks the picture in the rear half (PARK=1), Apps brings it
            # back with the same decoder. The viewer's parked / unparked lines are in carplay.log.
            if self.t_bg is None:
                if not e.fg:
                    self.t_bg = now
                    self.add('park: HOME seen %.0f s after the step start' % (now - self.t_step))
                elif over:
                    self.add('park: timeout - HOME not pressed within %d s' % secs)
                    self.finish('complete')
                    return
            elif e.fg:
                self.add('park: Apps seen %.1f s after HOME (PARK=%d)' % (now - self.t_bg, e.cfg['PARK']))
                self.finish('complete')
                return
            elif now - self.t_step >= max(secs, self.t_bg - self.t_step + P.PARK_AFTER_HOME):
                self.add('park: timeout - CarPlay not opened again within %d s of HOME' % P.PARK_AFTER_HOME)
                self.finish('complete')
                return
        self.write_note()

    def finish(self, how):
        self.add('test run %s' % how)
        name = os.path.join(self.dir, time.strftime('x19_%Y%m%d_%H%M%S.txt'))
        try:
            f = open(name, 'w')
            f.write('Excursion 19: CarPlay restart with the quiet gate + port power cycle + parked picture (docs/47)\n')
            f.write('result: %s\n\n' % how)
            f.write('\n'.join(self.lines) + '\n')
            for k in sorted(self.notes):
                for r in self.notes[k]:
                    f.write('%s: %r\n' % (k, r))
            f.close()
            open(os.path.join(self.dir, 'DONE'), 'w').write(how + '\n')
            try:
                os.remove(os.path.join(self.dir, 'STARTED'))
            except OSError:
                pass
        except Exception as ex:
            self.e.log('test report not written: %r' % (ex,))
        self.i = None
        self.write_note()
        self.e.sync()


# ------------------------------------------------------------------ the Excursion 25 check (docs/53)
class X25(object):
    """Once per card (X25=1; SPLIT_PLAN.md T0.4): does CarPlay pair with a new identity and the car's own
    device id (B3), and does the made-up black clip wake the decoder (B4)?

    Arm (first engine start): the car's pairing folder state/ moves to state_x8/ (kept) and only its
    setup_codes.txt comes back, so the receiver makes a new identity. Each session is then watched:
      identity  the first picture with a new identity in state/ (device_id.txt) = pass; two sessions past
                the role switch with no picture, a picture with no new identity, or a unit restart during a
                session = fail, and the old state/ is put back (the car pairs as it did before);
      clip      a pre-warm in front that counted PREWARM_PICS decoded pictures = pass; fewer = fail, and
                later sessions use data/prewarm_phone.h264 when the card has it.
    The link after the picture (X25_HOLD_S) is noted. Nothing for the owner to do: from the session start
    to the picture the screen says so (cp_proto.X25_STEPS). Done when both are judged:
    Documents/carplay/trial/x25_<time>.txt + x25_DONE. Progress lines in x25_log.txt, state in x25_state."""

    HOLD_S = float(os.environ.get('CP_TEST_X25_HOLD') or P.X25_HOLD_S)     # env: host tests only

    def __init__(self, eng):
        self.e = eng
        self.dir = os.path.join(eng.data_dir, 'trial')
        self.kv_path = os.path.join(self.dir, 'x25_state')
        self.on = False
        self.i = None                   # X25_STEPS index while a step is on the screen
        self.t_step = None
        self.cur = None                 # the session being watched
        self.cur_pic = False
        self.cur_held = False
        self.cur_switch = False
        self.noted = False              # the note over the picture is ours (removed only then)
        try:
            if not os.path.isdir(self.dir):
                os.makedirs(self.dir)
        except OSError:
            pass
        if os.path.exists(self.path('x25_DONE')):
            return
        self.on = True
        self.kv = common.read_kv(self.kv_path)
        if os.path.exists(self.path('x25_RUNNING')):
            self.add('the unit restarted during a check session: %s' % self.read('x25_RUNNING'))
            try:
                os.remove(self.path('x25_RUNNING'))
            except OSError:
                pass
            if self.kv.get('ident', 'pending') == 'pending':
                self.kv['ident'] = 'fail'
                self.restore()
                self.finish('interrupted (unit restart)')
                return
        if not self.kv.get('ident'):
            self.arm()
        else:
            eng.log('check (Excursion 25) continues: identity %s, clip %s' % (self.kv['ident'], self.kv['clip']))

    # -- files
    def path(self, name):
        return os.path.join(self.dir, name)

    def read(self, name):
        try:
            return open(self.path(name)).read().strip()
        except Exception:
            return ''

    def save(self):
        common.write_atomic(self.kv_path, ''.join(['%s=%s\n' % (k, self.kv[k]) for k in sorted(self.kv)]))

    def add(self, msg):
        line = '%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg)
        self.e.log('check: %s' % msg)
        try:
            f = open(self.path('x25_log.txt'), 'a')
            f.write(line + '\n')
            f.close()
        except Exception:
            pass

    # -- arm / restore
    def arm(self):
        e = self.e
        st = e.state_dir
        backup = ''
        if os.path.exists(os.path.join(st, 'identity_seed.hex')):
            backup = 'state_x8'
            if os.path.exists(os.path.join(e.data_dir, backup)):
                backup = 'state_x8_' + time.strftime('%Y%m%d_%H%M%S')
            try:
                os.rename(st, os.path.join(e.data_dir, backup))
                os.makedirs(st)
                codes = os.path.join(e.data_dir, backup, 'setup_codes.txt')
                if os.path.exists(codes):
                    shutil.copy(codes, os.path.join(st, 'setup_codes.txt'))
            except Exception as ex:
                self.add('could not move the pairing state aside (%r): check not run' % (ex,))
                self.kv = {'ident': 'fail', 'clip': 'pending', 'backup': '', 'fails': '0'}
                self.finish('not run (state not moved)')
                return
        self.kv = {'ident': 'pending', 'clip': 'pending', 'backup': backup, 'fails': '0'}
        self.save()
        e.sync()
        self.add('armed: %s; the receiver makes a new identity at the next session' % (
            'the pairing state moved to %s' % backup if backup else 'no pairing state on the card yet'))

    def restore(self):
        e = self.e
        b = self.kv.get('backup', '')
        if not b or not os.path.isdir(os.path.join(e.data_dir, b)):
            self.add('no old pairing state to put back')
            return
        keep = 'state_x25_' + time.strftime('%Y%m%d_%H%M%S')
        try:
            if os.path.isdir(e.state_dir):
                os.rename(e.state_dir, os.path.join(e.data_dir, keep))
            os.rename(os.path.join(e.data_dir, b), e.state_dir)
            self.add('old pairing state put back (the new one kept in %s)' % keep)
            self.kv['backup'] = ''
        except Exception as ex:
            self.add('putting the old pairing state back failed: %r' % (ex,))
        e.sync()

    # -- the screen
    def active(self):
        return self.on and self.i is not None

    def text(self, now):
        return P.x25_text(self.i, P.X25_STEPS[self.i][2] - (now - self.t_step))

    def write_note(self):
        p = os.path.join(self.e.t, 'note')
        try:
            if self.active():
                common.write_atomic(p, self.text(time.time()).replace('|', '\n') + '\n')
                self.noted = True
            elif self.noted:
                self.noted = False
                if os.path.exists(p):
                    os.remove(p)
        except Exception:
            pass

    def phone_clip(self):
        """The pre-warm clip for the next session."""
        if os.path.exists(self.path('x25_PHONE_CLIP')):
            alt = os.path.join(self.e.ship, 'prewarm_phone.h264')
            if os.path.exists(alt):
                return alt
        return os.path.join(self.e.ship, 'prewarm.h264')

    # -- watching
    def tick(self, now):
        if not self.on:
            return
        e = self.e
        s = e.sess
        if s is not None and s is not self.cur:
            self.cur, self.cur_pic, self.cur_held, self.cur_switch = s, False, False, False
            self.i, self.t_step = None, None
            self.add('session start (CarPlay in front: %s)' % e.fg)
        if s is None or s is not self.cur:
            return
        if self.i is None and not self.cur_pic and self.t_step is None and e.word is not None \
                and e.word[0] == 'connecting':
            self.i, self.t_step = 0, now     # after 'connecting' went out: the app's auto-front needs it
        if 'switch' in s.times.at and not self.cur_switch:
            self.cur_switch = True
            try:
                open(self.path('x25_RUNNING'), 'w').write('session started %s\n' % time.strftime('%H:%M:%S'))
            except Exception:
                pass
            e.sync()
        if s.video and not self.cur_pic:
            self.cur_pic = True
            self.i = None
            self.on_picture(s, now)
        if self.active() and now - self.t_step >= P.X25_STEPS[self.i][2]:
            self.add('no picture within %d s of the session start' % P.X25_STEPS[self.i][2])
            self.i = None
        if self.cur_pic and not self.cur_held and s.video_t is not None and now - s.video_t >= self.HOLD_S:
            self.cur_held = True
            self.add('link held: picture on for %d s' % self.HOLD_S)
            self.maybe_finish()
        if self.on:
            self.write_note()

    def judge_clip(self, s):
        if self.kv.get('clip') != 'pending':
            return
        if not s.prewarm or s.pw is None:
            why = 'simulated phone: no pre-warm' if self.e.sim else 'CarPlay not in front at the start'
            self.add('pre-warm not run (%s): judged at a later session' % why)
            return
        state, pics, secs = s.pw
        try:
            n = int(pics)
        except (TypeError, ValueError):
            n = 0
        need = max(1, self.e.cfg['PREWARM_PICS'])
        ok = n >= need
        self.kv['clip'] = 'pass' if ok else 'fail'
        self.add('pre-warm with %s: %s, %d decoded pictures counted (%d needed) in %.1f s: %s' % (
            os.path.basename(s.pw_clip or '-'), state, n, need, secs, 'PASS' if ok else 'FAIL'))
        if not ok:
            try:
                open(self.path('x25_PHONE_CLIP'), 'w').write('made-up clip failed\n')
            except Exception:
                pass
        self.save()

    def on_picture(self, s, now):
        st = self.e.state_dir
        dev = ''
        try:
            dev = open(os.path.join(st, 'device_id.txt')).read().strip()
        except Exception:
            pass
        ok_codes = []
        try:
            ok_codes = [l.split()[1] for l in open(os.path.join(st, 'setup_attempts.txt')) if l.split()[2:3] == ['ok']]
        except Exception:
            pass
        peers = 0
        try:
            peers = len([l for l in open(os.path.join(st, 'peers.txt')) if l.strip()])
        except Exception:
            pass
        new_id = bool(dev) and os.path.exists(os.path.join(st, 'identity_seed.hex'))
        self.add('first picture %.0f s after the session start; device id %s, pair-setup %s, %d phone(s) paired' % (
            now - s.t0, dev or 'none (old identity)', 'ok with code %s' % ok_codes[-1] if ok_codes else 'not seen',
            peers))
        self.judge_clip(s)
        if self.kv.get('ident') == 'pending':
            if new_id:
                self.kv['ident'] = 'pass'
                self.kv['device_id'] = dev
                self.add('identity: PASS (new identity, device id %s)' % dev)
            else:
                self.kv['ident'] = 'fail'
                self.add('identity: FAIL (a picture, but no new identity in state/)')
                self.restore()
            self.save()
        self.maybe_finish()

    def session_over(self, sess, now):
        if not self.on or sess is not self.cur:
            return
        try:
            os.remove(self.path('x25_RUNNING'))
        except OSError:
            pass
        self.i = None
        self.write_note()
        reason = sess.exit_reason or ''
        if self.cur_pic:
            if not self.cur_held and sess.video_t is not None:
                self.add('session ended %.0f s after the picture: %s' % (now - sess.video_t, reason))
            self.maybe_finish(final=True)
            return
        if not self.cur_switch or reason == 'app-closed':
            self.add('session ended before the role switch or by the owner (%s): not counted' % (reason or '-'))
            return
        self.judge_clip(sess)
        fails = int(self.kv.get('fails', '0') or 0) + 1
        self.kv['fails'] = str(fails)
        self.add('session %d ended with no picture: %s' % (fails, reason or '-'))
        if fails >= 2 and self.kv.get('ident') == 'pending':
            self.kv['ident'] = 'fail'
            self.add('identity: FAIL (two sessions with no picture)')
            self.restore()
        self.save()
        self.maybe_finish(final=True)

    def maybe_finish(self, final=False):
        """Over when the identity failed, or both are judged and the session's link was watched
        (X25_HOLD_S of picture, or the session ended)."""
        k = self.kv
        if k.get('ident') == 'fail' or (k.get('ident') == 'pass' and k.get('clip') != 'pending'
                                         and (self.cur_held or final)):
            self.finish('identity %s, clip %s' % (k.get('ident'), k.get('clip')))

    def finish(self, how):
        if not self.on:
            return
        self.add('check over: %s' % how)
        name = self.path(time.strftime('x25_%Y%m%d_%H%M%S.txt'))
        try:
            f = open(name, 'w')
            f.write('Excursion 25: CarPlay with a new pairing identity and the made-up black clip (docs/53)\n')
            f.write('result: %s\n' % how)
            for k in sorted(self.kv):
                f.write('%s: %s\n' % (k, self.kv[k]))
            f.write('\n')
            try:
                f.write(open(self.path('x25_log.txt')).read())
            except Exception:
                pass
            f.close()
            open(self.path('x25_DONE'), 'w').write(how + '\n')
            self.save()
            try:
                os.remove(self.path('x25_RUNNING'))
            except OSError:
                pass
        except Exception as ex:
            self.e.log('check report not written: %r' % (ex,))
        self.on = False
        self.i = None
        self.write_note()
        self.e.sync()


# ------------------------------------------------------------------ the engine
class Engine(object):
    def __init__(self, app_dir, data_dir, wid, w, h):
        self.app_dir, self.data_dir = app_dir, data_dir
        self.wid, self.w, self.h = wid, w, h
        self.run_dir = os.environ.get('CP_RUN_DIR') or os.path.dirname(HERE)
        self.guard_t, self.guard_low = 0, False
        self.pidfile = os.path.join(os.path.dirname(self.run_dir), 'engine.pid')   # /tmp/g80carplay/engine.pid
        self.t = os.path.join(self.run_dir, 't')
        self.out = os.path.join(self.run_dir, 'out')
        self.status_path = os.path.join(self.t, 'status')
        self.fifo = os.path.join(self.t, 'video.fifo')
        self.state_dir = os.path.join(data_dir, 'state')
        # the shipped data (prewarm clip, state seed, sim): in the RAM copy, else on the card
        self.ship = os.path.join(self.run_dir, 'data')
        if not os.path.isdir(self.ship):
            self.ship = os.path.join(app_dir, 'data')
        self.blocked = None              # 'card': the excursion 15 card is running
        self.log = Log(os.path.join(data_dir, 'carplay.log') if data_dir else None)
        self.fake = os.environ.get('CP_FAKE_BIN', '')
        self.usb_root = os.environ.get('CP_USB_ROOT', '/sys/bus/usb/devices')
        self.net_root = os.environ.get('CP_NET_ROOT', '/sys/class/net')
        self.ifconfig = os.environ.get('CP_IFCONFIG', 'ifconfig')
        self.no_view = os.environ.get('CP_NO_VIEW', '') == '1'
        self.q = queue.Queue()
        self.wake = threading.Event()
        self.keys_sock = None
        self.fg = False
        self.quitting = False
        self.word = None
        self.sess = None
        self.core = None
        self.viewer = None
        self.host_proc = None
        self.drain_fd = None
        self.cfg = {}
        self.sim = False
        self.env = {}
        self.port_device_t = None        # the port was left in device mode: hand it back (quiet) from then on
        self.port_proc = None            # ('host' | 'cycle', Proc, result path)
        self.cycles = []
        self.view_ev_off = 0
        self.kmark = None
        self.trial = None
        self.x25 = None

    # -- the pipe to cp_app.py
    def say(self, line):
        try:
            sys.stdout.write(line + '\n')
            sys.stdout.flush()
        except Exception:
            self.quitting = True           # nobody listens: tear down and leave

    def testing(self):
        return (self.trial is not None and self.trial.active()) or (self.x25 is not None and self.x25.active())

    def set_word(self, word, text=''):
        if word != 'test' and self.testing():
            return                          # the test run's screen wins while it runs
        if (word, text) != self.word:
            if word != 'test' or self.word is None or self.word[0] != 'test' or \
                    text.split('|')[0] != self.word[1].split('|')[0]:
                self.log('state %s %s' % (word, text.split('|')[0] if word == 'test' else text))
            self.word = (word, text)
            self.say('state %s %s' % (word, text) if text else 'state %s' % word)

    def reader(self):
        while True:
            try:
                line = sys.stdin.readline()
            except Exception:
                line = ''
            if not line:
                self.q.put(('quit', 'stdin closed'))
                return
            if not isinstance(line, str):
                line = line.decode('ascii', 'replace')
            cmd = P.parse_app_line(line)
            if cmd is not None:
                self.q.put(cmd)
                self.wake.set()

    # -- set-up
    def load_config(self):
        notes = []
        cfg = None
        for p in (os.path.join(self.app_dir, 'data', 'config.txt'), os.path.join(self.data_dir, 'config.txt')):
            try:
                text = open(p).read()
            except Exception:
                continue
            cfg = P.parse_config(text, cfg, notes)
        self.cfg = cfg or P.parse_config('')
        for n in notes:
            self.log(n)
        self.sim = self.cfg['SIMULATE'] == 1

    def setup_env(self):
        env = dict(os.environ)
        env.update({'HOME': self.run_dir, 'GST_REGISTRY': os.path.join(self.run_dir, 'registry.bin'),
                    'DISPLAY': env.get('DISPLAY') or ':0', 'LANG': 'C', 'LC_ALL': 'C'})
        if 'XAUTHORITY' not in env and os.path.exists('/home/meego/.Xauthority'):
            env['XAUTHORITY'] = '/home/meego/.Xauthority'
        dec = self.cfg['DECODER']
        x15 = {'TMP': self.t, 'FIFO': self.fifo, 'STATUS': self.status_path, 'OUT': self.out,
               'TOUCH_PORT': PORT_TOUCH, 'KEYS_PORT': PORT_KEYS, 'HOLD': HOLD, 'END_AT': 0,
               'LOG_UNTIL': 1, 'NATIVE_SAVE_KB': 0, 'PERSIST': 1, 'STRIP_H': 0, 'PREFLIGHT': 0, 'GUIDE': 0,
               'ASK': 0, 'EXIT_TEST': 'back', 'STRICT': 0, 'JOG_EXIT_ON': 0, 'KEYS_GRAB': 0, 'JOG_LEAK': 0,
               'GUIDE_CAPS': '', 'DECODER': 'mix' if dec == 'auto' else dec, 'VIDEO_MAP': self.cfg['VIDEO_MAP'],
               'PHONE_H': P.phone_height(self.cfg['PHONE_H'], self.h),
               'JOG': self.cfg['JOG'], 'JOG_AXIS': self.cfg['JOG_AXIS'], 'LINK_GRACE': self.cfg['LINK_GRACE'],
               'RIDE_OUT': self.cfg['RIDE_OUT'],
               'PHONE_SILENT_WARN': self.cfg['PHONE_SILENT_WARN'],
               'PHONE_SILENT_EXIT': self.cfg['PHONE_SILENT_EXIT'], 'NATIVE': self.cfg['NATIVE'],
               'NATIVE_QUEUE': self.cfg['NATIVE_QUEUE'], 'NATIVE_AUD': self.cfg['NATIVE_AUD'], 'MAX_FPS': self.cfg['MAX_FPS'],
               'PREWARM_SECS': self.cfg['PREWARM_SECS'], 'PREWARM_PICS': self.cfg['PREWARM_PICS'],
               'PARK': self.cfg['PARK'], 'PARK_MAX': self.cfg['PARK_MAX'], 'PIC_COUNT': self.cfg['PIC_COUNT'],
               'LIB': '-', 'CPSTREAM': '-', 'CPAUDIO': '-', 'CPSIRI': '-', 'CPKEYS': '-',
               'MUSIC': self.cfg['MUSIC'], 'MUSIC_DEV': self.cfg['MUSIC_DEV'], 'MUSIC_HOLD': self.cfg['MUSIC_HOLD'],
               'NAVI': self.cfg['NAVI'], 'NAVI_VOICE': self.cfg['NAVI_VOICE'],
               'NAVI_LEVEL': self.cfg['NAVI_LEVEL'], 'SIRI_LEVEL': self.cfg['SIRI_LEVEL'], 'CALL_KEYS': self.cfg['CALL_KEYS'],
               'SIRI': self.cfg['SIRI'], 'SIRI_HOLD_MS': self.cfg['SIRI_HOLD_MS'], 'SIRI_DUPLEX': self.cfg['SIRI_DUPLEX'],
               'AUDIO': int(os.environ.get('G80_AUDIO') == '1'),      # the launcher shares the sound out (cp_share.py)
               'WHEEL': int(os.environ.get('G80_KEYS') == '1'),      # and the wheel's buttons
               'HUD': self.cfg['HUD'], 'HUD_METRIC': self.cfg['HUD_METRIC'], 'HUD_DUMP': self.data_dir or '',
               'HUD_PROFILE': os.pathsep.join([os.path.join(self.ship, 'hud_profile.txt'),
                                               os.path.join(self.data_dir or self.ship, 'hud_profile.txt')])}
        for k, v in x15.items():
            env['X15_' + k] = str(v)
        if self.sim and 'X15_LINK_IFACE' not in env:
            env['X15_LINK_IFACE'] = '-'
        # the boot prime's read of the MFi chip's certificate (cp_prime.py; root 0600, checked again by the
        # receiver): no certificate read on the chip right after a plug-in
        cert = os.path.join(os.path.dirname(self.run_dir), 'stage', 'chip_cert.der')
        if os.path.exists(cert):
            env['X15_CHIP_CERT'] = cert
        env['CP_WID'], env['CP_W'], env['CP_H'] = str(self.wid), str(self.w), str(self.h)
        env['PYTHONPATH'] = os.pathsep.join([d for d in SRC_DIRS if os.path.isdir(d)])
        self.env = env
        try:
            shutil.copy('/app/bin/gst-registry', env['GST_REGISTRY'])
        except Exception:
            pass

    def native(self):
        """The decrypt library and the native data plane: linked on the Mac (lib/libcpchacha.so,
        lib/cpstream); if either does not run here, link the shipped objects with the unit's gcc as the
        card did (docs/13 section 18.3); else the Python path (slower, still works)."""
        lib = find_file('libcpchacha.so')
        py = sys.executable or 'python'
        chk = '%s -c "import ctypes, sys; sys.exit(ctypes.CDLL(sys.argv[1]).cp_version() != 1)" %%s >/dev/null 2>&1' % py

        def ok_lib(p):
            return os.path.exists(p) and subprocess.call(chk % p, shell=True) == 0
        if not ok_lib(lib):
            obj = find_file('cpchacha.obj')
            lib = os.path.join(self.run_dir, 'libcpchacha.so')
            if not (os.path.exists(obj) and self.run_quiet(['gcc', '-shared', '-o', lib, obj]) == 0 and ok_lib(lib)):
                lib = '-'
        stream = '-'
        if self.cfg['NATIVE'] == 1:
            cand = find_file('cpstream')
            if not (os.path.exists(cand) and self.run_quiet([cand, '--version']) == 0):
                cand = os.path.join(self.run_dir, 'cpstream')
                objs = [find_file('cpstream.obj'), find_file('cpchacha.obj')]
                if not (all([os.path.exists(o) for o in objs]) and
                        self.run_quiet(['gcc', '-o', cand] + objs + ['-lpthread']) == 0 and
                        self.run_quiet([cand, '--version']) == 0):
                    cand = '-'
            stream = cand
        self.env['X15_LIB'], self.env['X15_CPSTREAM'] = lib, stream
        # the music mixer (section 11), Siri's sound and the voice button (section 12): no Python fallback
        for name, objs, libs in (('cpaudio', ('cpaudio.obj', 'cpchacha.obj'), ('-lpthread', '-lrt')),
                                 ('cpsiri', ('cpsiri.obj', 'cpchacha.obj'), ('-lpthread', '-lrt', '-lm')),
                                 ('cpkeys', ('cpkeys.obj',), ('-lrt',))):
            cand = find_file(name)
            if not (os.path.exists(cand) and self.run_quiet([cand, '--version']) == 0):
                cand = os.path.join(self.run_dir, name)
                objs = [find_file(o) for o in objs]
                if not (all([os.path.exists(o) for o in objs]) and
                        self.run_quiet(['gcc', '-o', cand] + objs + list(libs)) == 0 and
                        self.run_quiet([cand, '--version']) == 0):
                    cand = '-'
            self.env['X15_' + name.upper()] = cand
        self.log('native decrypt %s, data plane %s' % (lib, stream))

    def run_quiet(self, cmd, timeout=20.0):
        """Run a short command, killed at timeout; its exit code (-1 = could not run / killed)."""
        try:
            p = subprocess.Popen(cmd, stdout=open(os.devnull, 'w'), stderr=subprocess.STDOUT, close_fds=True)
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

    def sync(self):
        self.run_quiet([os.environ.get('CP_SYNC') or 'sync'], 10.0)      # env: host tests only

    def prepare_tmp(self):
        """A clean RAM folder for one session (exit file, status, FIFO, report)."""
        for d in (self.t, self.out):
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
        os.makedirs(os.path.join(self.out, 'roleswitch'))
        os.mkfifo(self.fifo)
        common.set_ui_mode(self.t, common.UI_ACTIVE if self.fg else common.UI_SUSPENDED, 'engine')
        if self.drain_fd is not None:
            try:
                os.close(self.drain_fd)
            except OSError:
                pass
            self.drain_fd = None
        if self.no_view:              # no viewer (host tests): the engine drains the FIFO itself
            self.drain_fd = os.open(self.fifo, os.O_RDWR | os.O_NONBLOCK)
        self.env['X15_FORENSICS'] = '%d' % (self.cfg['REPORT'] == 1)      # nobody would read them
        if self.cfg['REPORT'] == 1:
            self.env['X15_LOG_UNTIL'] = str(int(time.time()) + self.cfg['LOG_SECS'])
        else:
            self.env['X15_LOG_UNTIL'] = '1'

    def ram_guard(self, now):
        """/tmp is a 20 MB RAM disk shared by the whole head unit, and a session lasts as long as the drive:
        no file of ours there may grow without end, whatever writes it. Every 30 s: a file over the cap is
        emptied, and little free space is logged once with the biggest files, whoever owns them."""
        if now < self.guard_t:
            return
        self.guard_t = now + GUARD_S
        cap = GUARD_CAP * (16 if self.cfg['REPORT'] == 1 else 1)
        for d, size, path in tmp_files([self.t, self.out]):
            if size > cap:
                try:
                    f = open(path, 'r+')
                    f.truncate(0)
                    f.close()
                except (IOError, OSError):
                    continue
                self.log('ram guard: %s was %d KB: emptied' % (os.path.basename(path), size // 1024))
        try:
            v = os.statvfs(self.run_dir)
            free = v.f_bavail * v.f_frsize
        except OSError:
            return
        if free < GUARD_FREE and not self.guard_low:
            top = sorted(tmp_files(['/tmp']), key=lambda x: -x[1])[:5]
            self.log('ram guard: only %d KB free in /tmp; biggest: %s' % (
                free // 1024, ', '.join(['%s %d KB' % (p, s // 1024) for _d, s, p in top])))
        self.guard_low = free < GUARD_FREE * 2 if self.guard_low else free < GUARD_FREE

    # -- the phone
    def phone_present(self):
        try:
            names = os.listdir(self.usb_root)
        except OSError:
            return False
        for n in names:
            if ':' in n or '-' not in n or not n[0].isdigit():
                continue
            try:
                if open(os.path.join(self.usb_root, n, 'idVendor')).read().strip() == '05ac':
                    return True
            except Exception:
                continue
        return False

    def console_foreign(self):
        """True when a USB device that is not Apple's (a stick, a reader; hubs do not count) is on the console
        port 1-1 or behind a hub on it: the bad cable guard never power-cycles the port then."""
        try:
            names = os.listdir(self.usb_root)
        except OSError:
            return False
        for n in names:
            if ':' in n or not (n == '1-1' or n.startswith('1-1.')):
                continue
            d = os.path.join(self.usb_root, n)
            try:
                vid = open(os.path.join(d, 'idVendor')).read().strip().lower()
            except Exception:
                continue
            try:
                cls = open(os.path.join(d, 'bDeviceClass')).read().strip()
            except Exception:
                cls = ''
            if vid != '05ac' and cls != '09':
                return True
        return False

    # -- children
    def py(self, name):
        if self.fake:
            return [sys.executable, os.path.join(self.fake, name)]
        return [sys.executable or 'python', find_file(name)]

    def consume_boot_warm(self):
        """Release any boot prewarmer (cp_warm.py) before a session starts. Returns 'warm' / 'released' / 'none'."""
        warm_dir = os.environ.get('CP_WARM_DIR') or (None if self.fake else '/tmp/g80carplay_warm')
        if not warm_dir:
            return 'none'
        try:
            import cp_warm
            return cp_warm.release_boot_warm(warm_dir)
        except Exception as e:
            self.log('boot warm release: %r' % (e,))
            return 'none'

    def start_viewer(self, prewarm):
        if self.no_view:
            return
        env = dict(self.env)
        env['CP_START'] = 'active' if self.fg else 'suspended'
        if prewarm:
            clip = self.x25.phone_clip() if self.x25 is not None else os.path.join(self.ship, 'prewarm.h264')
            env['X15_PREWARM_CLIP'] = clip
            if self.sess is not None:
                self.sess.pw_clip = clip
        out = None
        if self.cfg['REPORT'] == 1:
            out = open(os.path.join(self.out, 'view_stdout.txt'), 'a')
        self.viewer = Proc('viewer', self.py('cp_view.py') + [self.out], env, stdin=subprocess.PIPE,
                           stdout=out, log=self.log)

    def viewer_alive(self):
        return self.no_view or (self.viewer is not None and self.viewer.alive())

    def stop_viewer(self, now, final=False):
        if self.viewer is not None and self.viewer.alive() and not self.viewer.asked:
            self.viewer.asked = True
            if not self.viewer.send('quit'):
                self.viewer.signal(signal.SIGINT)

    def kill_viewer(self):
        if self.viewer is not None and self.viewer.alive():
            self.viewer.signal(signal.SIGKILL)
        if not self.fake:
            self.run_quiet(['killall', 'gst-launch-0.10'], 5.0)   # as the card: no decoder outlives a session
        self.viewer = None

    def start_receiver(self):
        if self.sim:
            simdir = os.path.join(self.ship, 'sim')
            cmd = self.py('x15_live.py') + ['sim', self.out, str(HOLD - 20), simdir]
        else:
            if not os.path.isdir(self.state_dir):
                try:
                    os.makedirs(self.state_dir)
                except OSError:
                    pass
            self.seed_state()
            cmd = self.py('x15_live.py') + ['run', self.out, str(HOLD - 20), os.path.join(self.t, 'ready'),
                                            self.state_dir]
        return Proc('receiver', cmd, self.env, stdout=self.report_file('x15_stdout.txt'), log=self.log)

    def report_file(self, name):
        """A child's stdout: in the RAM report with REPORT=1, else nowhere (a whole drive of output must
        never fill the 20 MB /tmp that the exit and minimize paths live in, docs/34 section 0)."""
        if self.cfg.get('REPORT') == 1:
            return open(os.path.join(self.out, name), 'w')
        return None

    def seed_state(self):
        """Pairing state lives in Documents/carplay/state on the card; a fresh card starts from the
        shipped seed (data/state_seed: the last car pairing + setup codes), never overwriting."""
        seed = os.path.join(self.ship, 'state_seed')
        if not os.path.isdir(seed) or os.path.exists(os.path.join(self.state_dir, 'setup_codes.txt')):
            return
        for n in os.listdir(seed):
            try:
                shutil.copy(os.path.join(seed, n), os.path.join(self.state_dir, n))
            except Exception:
                pass

    def start_roleswitch(self):
        if self.sim:
            return None
        path = os.path.join(self.out, 'roleswitch', 'session.txt')
        try:                                   # one log per run: the bad cable guard starts many in one session,
            os.rename(path, path[:-4] + '_prev.txt')      # and an old RESULT line must not answer for a new run
        except OSError:
            pass
        cmd = self.py('roleswitch.py') + ['session', '--hold', str(HOLD), '--no-tty', '--ncm-down',
                                          '--quiet', '%d,%d' % (self.cfg['PORT_QUIET_MIN'], self.cfg['PORT_QUIET_MAX']),
                                          '--busy-leave',
                                          '--stop-file', os.path.join(self.t, 'switch_back'),
                                          '--log', path]
        return Proc('roleswitch', cmd, self.env, stdout=self.report_file(os.path.join('roleswitch', 'session_stdout.txt')),
                    log=self.log)

    def stop_early_receiver(self, rx):
        """A receiver from before the role switch: nothing of the phone's is open yet, so kill it. No wait
        here (the loop never blocks); the 2 s rx_pause that follows covers its end."""
        if rx is not None and rx.alive():
            rx.signal(signal.SIGKILL)

    def carrier(self):
        """ncm0's carrier: True / False, None when there is no ncm0 (or it cannot be read)."""
        try:
            return open(os.path.join(self.net_root, 'ncm0', 'carrier')).read().strip() == '1'
        except Exception:
            return None

    def force_host(self):
        self.host_proc = Proc('roleswitch-host', self.py('roleswitch.py') + ['host'], self.env, log=self.log)

    def ifconfig_down(self):
        if not self.sim:
            self.run_quiet([self.ifconfig, 'ncm0', 'down'], 5.0)

    # -- commands from cp_app.py
    def on_cmd(self, cmd, now):
        c = cmd[0]
        if c == 'quit':
            if not self.quitting:
                self.log('quit (%s)' % (cmd[1] if len(cmd) > 1 else 'asked'))
            self.quitting = True
        elif c in ('fg', 'bg'):
            self.fg = c == 'fg'
            if not self.fg and self.cfg.get('JOG') == 'knob' and self.sess is not None and self.sess.step_name == 'run':
                self.udp_key('N reset')
            self.log('ui %s (session %s, viewer %s)' % (c, self.sess.step_name if self.sess else 'none',
                                                         'alive' if self.viewer is not None and self.viewer.alive() else 'none'))
            # in memory first: the viewer drops its window and decoder at once (docs/34 section 4.3);
            # the file only tells the receiver not to nudge for key frames while nobody looks
            if self.viewer is not None and self.viewer.alive():
                self.viewer.send('resume' if self.fg else 'suspend')
            elif self.fg and self.sess is not None and self.sess.step_name == 'run':
                self.start_viewer(prewarm=False)
            if os.path.isdir(self.t):
                common.set_ui_mode(self.t, common.UI_ACTIVE if self.fg else common.UI_SUSPENDED, 'app')
        elif c == 'start':
            if self.blocked == 'card':
                if self.other_owner() == 'card':
                    return
                self.blocked = None          # the card has ended since: start for real
                self.wait_old_engine()
                self.native()
                self.core = self.new_core()
                self.set_word('idle')
            if self.core is not None:
                self.core.request_start()
        elif c == 'hud-clear':
            # MENU > Clear navi arrow: the receiver's relay clears the HUD and dumps its history to the card
            # (x15_live key line "H clear", dump in X15_HUD_DUMP = Documents/carplay)
            running = self.sess is not None and self.sess.step_name == 'run'
            self.log('hud clear asked (session %s)' % (self.sess.step_name if self.sess else 'none'))
            if running:
                self.udp_key('H clear')
        elif c == 'set':
            key, val = cmd[1], cmd[2]
            self.cfg[key] = val
            if key == 'RIDE_OUT':
                self.env['X15_RIDE_OUT'] = str(val)
            elif key == 'MUSIC':             # live, and for the next receiver
                self.env['X15_MUSIC'] = str(val)
                self.udp_key('M %d' % val)
            elif key == 'NAVI':              # the same
                self.env['X15_NAVI'] = str(val)
                self.udp_key('V %d' % val)
            elif key == 'NAVI_VOICE':        # the same
                self.env['X15_NAVI_VOICE'] = str(val)
                self.udp_key('V voice %d' % val)
            elif key in P.LEVEL_KEYS:
                self.env['X15_' + key] = str(val)
                self.udp_key('%s level %d' % (key[0] if key[0] == 'S' else 'V', val))
            elif key == 'SIRI':
                self.env['X15_SIRI'] = str(val)
                self.udp_key('S %d' % val)
            self.log('setting: %s=%d' % (key, val))
        elif c in ('jog', 'media', 'knob-btn', 'knob-tilt'):
            line = P.receiver_key_line(cmd)
            if line and self.sess is not None and self.sess.step_name == 'run':
                self.udp_key(line)

    def udp_key(self, line):
        """One line to the receiver's key socket (x15_live.key_loop). Never raises."""
        import socket
        try:
            if self.keys_sock is None:
                self.keys_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.keys_sock.sendto(line.encode('ascii'), ('127.0.0.1', PORT_KEYS))
        except Exception:
            try:
                if self.keys_sock is not None:
                    self.keys_sock.close()
            except Exception:
                pass
            self.keys_sock = None

    def new_core(self):
        core = P.EngineCore(self.cfg['PLUG_SETTLE'], auto=self.cfg['AUTO_RECONNECT'] == 1,
                            auto_max=self.cfg['AUTO_MAX'])
        g = os.environ.get('CP_TEST_GRACE', '')      # host tests: a shorter after-session grace
        if g:
            core.GRACE_S = float(g)
        return core

    # -- main loop
    def other_owner(self):
        """Another CarPlay is in charge: the excursion 15 card, or an older engine (still tearing down)."""
        if pid_alive(read_pid(X15_CARD_PID)) and read_pid(X15_CARD_PID) != os.getpid():
            return 'card'
        return None

    def wait_old_engine(self):
        old = read_pid(self.pidfile)
        if old and old != os.getpid() and P.engine_running(old):
            self.log('an older engine (pid %d) is still running: asking it to end' % old)
            self.set_word('closing', 'Closing the last session')
            try:
                os.kill(old, signal.SIGTERM)
            except OSError:
                pass
            end = time.time() + 90                  # its teardown: receiver 10 s + switch back 60 s + host 30 s
            while P.engine_running(old) and time.time() < end:
                time.sleep(0.5)
            if P.engine_running(old):
                self.log('older engine still alive after 90 s: kill -9')
                try:
                    os.kill(old, signal.SIGKILL)
                except OSError:
                    pass
        try:
            d = os.path.dirname(self.pidfile)
            if not os.path.isdir(d):
                os.makedirs(d)
            open(self.pidfile + '.new', 'w').write('%d\n' % os.getpid())
            os.rename(self.pidfile + '.new', self.pidfile)
        except Exception:
            pass

    # -- the port after a session (docs/47): hand back a port left in device mode; power-cycle
    def port_busy(self):
        return self.port_proc is not None

    def start_port(self, kind, now):
        path = os.path.join(self.run_dir, 'port_%s.txt' % kind)
        try:
            os.remove(path)
        except OSError:
            pass
        if kind == 'host':
            args = ['host', '--quiet', '2,20', '--busy-leave']
        else:
            args = ['cycle', '--off-ms', '1000']
        self.port_proc = (kind, Proc('port-' + kind, self.py('roleswitch.py') + args + ['--log', path], self.env,
                                     log=self.log), path, now)

    def port_tick(self, now):
        if self.port_proc is not None:
            kind, proc, path, t0 = self.port_proc
            if proc.alive() and now - t0 < 60:
                return
            if proc.alive():
                proc.signal(signal.SIGKILL)
            res = read_results(path)
            self.port_proc = None
            if kind == 'host':
                if res.get('restored_host') == 'True':
                    self.log('port handed back to host mode (quiet %s)' % res.get('quiet', '-'))
                    self.port_device_t = None
                else:
                    self.log('port still in device mode (%s): next try in 60 s' % (res or 'no result'))
                    self.port_device_t = now + 60
            else:
                self.log('port power cycle: ok %s, phone back %s after %s s, switch %s -> %s, regs %s -> %s%s' % (
                    res.get('ok', '-'), res.get('phone_back', '-'), res.get('phone_back_s', ''),
                    res.get('ucs_mode', '-'), res.get('ucs_restored', '-'), res.get('regs_before', '-'),
                    res.get('regs_after', '-'), ' REFUSED: ' + res['refused'] if res.get('refused') else ''))
                if self.trial is not None:
                    self.trial.note('cycle', res)
            return
        if self.sess is None and self.port_device_t is not None and now >= self.port_device_t and not self.sim:
            self.start_port('host', now)

    def after_session(self, sess, now):
        """A session is over (its switch back done): what the port needs next."""
        r = sess.rs_result
        if self.trial is not None:
            self.trial.note('over', dict(r, reason=sess.exit_reason or ''))
        if r.get('left_device') == 'True':
            self.log('the port stays in device mode until the link is quiet (docs/47)')
            self.port_device_t = now + 20
            return
        forced = sess.exit_reason == 'trial-cycle'
        if self.sim or not (forced or (self.cfg['PORT_CYCLE'] == 1 and r.get('phone_back_as_device') == 'False')):
            return
        self.cycles = [t for t in self.cycles if now - t < 600]
        if len(self.cycles) >= 3 and not forced:
            self.log('port power cycle skipped: 3 in the last 10 min')
            return
        self.cycles.append(now)
        self.log('power-cycling the port (%s)' % ('test 2' if forced else 'the iPhone did not come back'))
        self.start_port('cycle', now)

    # -- temporary diagnostics (UNIT_LOGS=1, docs/47): the unit's own logs onto the card
    def collect_unit_logs(self):
        base = os.path.join(self.data_dir, 'unit')
        dst = os.path.join(base, time.strftime('u_%Y%m%d_%H%M%S'))

        def tail(src, name, n):
            try:
                f = open(src, 'rb')
                try:
                    f.seek(0, 2)
                    size = f.tell()
                    f.seek(max(0, size - n))
                    data = f.read()
                finally:
                    f.close()
                open(os.path.join(dst, name), 'wb').write(data)
                return data
            except Exception:
                return b''
        try:
            os.makedirs(dst)
            for n in ('shell.log', 'shell.log.1', 'launcher.log', 'launcher.log.1', 'launcher.err'):
                tail('/usr_data/g80/log/' + n, n, 300000)
            kern = []
            for n in ('messages.old', 'messages'):
                d = tail('/log_data/log/' + n, n, 1500000)
                kern += kernel_lines(d.decode('ascii', 'replace'))
            tail('/log_data/log/log.log', 'log.log', 1500000)
            open(os.path.join(dst, '00_kernel_lines.txt'), 'w').write('\n'.join(kern[-3000:]) + '\n')
            try:
                dm = subprocess.Popen(['dmesg'], stdout=subprocess.PIPE).communicate()[0]
                open(os.path.join(dst, 'dmesg_now.txt'), 'wb').write(dm)
            except Exception:
                pass
            old = sorted([d for d in os.listdir(base) if d.startswith('u_')])
            for d in old[:-6]:
                shutil.rmtree(os.path.join(base, d), ignore_errors=True)
            self.sync()
            self.log('unit logs copied to %s' % dst)
        except Exception as e:
            self.log('unit logs not copied: %r' % (e,))

    def kernel_since(self):
        """The kernel's USB lines since the last call (UNIT_LOGS), into carplay.log."""
        try:
            dm = subprocess.Popen(['dmesg'], stdout=subprocess.PIPE).communicate()[0].decode('ascii', 'replace')
        except Exception:
            return
        lines = kernel_lines(dm)
        if self.kmark is not None and self.kmark in lines:
            lines = lines[lines.index(self.kmark) + 1:]
        if lines:
            self.kmark = lines[-1]
        for l in lines[-30:]:
            self.log('kernel: %s' % l.strip()[:200])

    def view_events(self):
        """The viewer's own timeline (resume, window, decoder start, picture up) into carplay.log."""
        p = os.path.join(self.t, 'view_events')
        try:
            size = os.path.getsize(p)
        except OSError:
            self.view_ev_off = 0
            return
        if size < self.view_ev_off:
            self.view_ev_off = 0
        if size == self.view_ev_off:
            return
        try:
            f = open(p)
            f.seek(self.view_ev_off)
            data = f.read()
            f.close()
        except Exception:
            return
        self.view_ev_off = size
        for l in data.splitlines()[-20:]:
            self.log('viewer: %s' % l[:200])

    def save_report(self):
        if self.cfg.get('REPORT') != 1 or not os.path.isdir(self.out):
            return
        base = os.path.join(self.data_dir, 'reports')
        try:
            if not os.path.isdir(base):
                os.makedirs(base)
            shutil.copytree(self.out, os.path.join(base, time.strftime('cp_%Y%m%d_%H%M%S')))
            old = sorted([d for d in os.listdir(base) if d.startswith('cp_')])
            for d in old[:-3]:
                shutil.rmtree(os.path.join(base, d), ignore_errors=True)
        except Exception as e:
            self.log('report not saved: %r' % (e,))

    def run(self):
        self.load_config()
        self.setup_env()
        self.log('engine start: pid %d, app %s, wid %s %dx%d, simulate %d, from the %s, chip certificate %s, the launcher shares out: %s' % (
            os.getpid(), self.app_dir, self.wid, self.w, self.h, self.sim,
            'boot RAM stage' if os.environ.get('CP_STAGED') == '1' else 'card',
            'from the boot read' if 'X15_CHIP_CERT' in self.env else 'read at connect',
            ' '.join([w for w, k in (('sound', 'G80_AUDIO'), ('buttons', 'G80_KEYS')) if os.environ.get(k) == '1']) or 'nothing'))
        signal.signal(signal.SIGTERM, lambda s, f: self.q.put(('quit', 'SIGTERM')))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        th = threading.Thread(target=self.reader)
        th.daemon = True
        th.start()
        self.set_word('connecting', 'Starting')
        if self.other_owner() == 'card':
            self.log('the CarPlay card is running: not starting')
            self.set_word('error', 'The CarPlay card is running.')
            self.blocked = 'card'
            self.core = self.new_core()
            self.core.fail('card')
        else:
            self.wait_old_engine()
            self.native()
            self.core = self.new_core()
            if not self.sim and not self.fake:
                if self.cfg['UNIT_LOGS'] == 1:
                    th2 = threading.Thread(target=self.collect_unit_logs)
                    th2.daemon = True
                    th2.start()
                if otg_mode() == 'device':
                    self.log('the port is in device mode at the start: handing it back once quiet')
                    self.port_device_t = time.time()
            if self.cfg['TRIAL'] == 1 and not self.sim:
                self.trial = Trial(self)
            if self.cfg['X25'] == 1:
                self.x25 = X25(self)
        while True:
            self.wake.clear()
            now = time.time()
            try:
                while True:
                    self.on_cmd(self.q.get_nowait(), now)
            except queue.Empty:
                pass
            if self.drain_fd is not None:
                try:
                    while os.read(self.drain_fd, 65536):
                        pass
                except OSError:
                    pass
            if self.sess is not None:
                if self.quitting and self.sess.step_name == 'start':
                    self.sess.done = True            # nothing was started yet
                    self.sess.exit_reason = 'app-closed'
                elif self.quitting and self.sess.step_name in ('prewarm', 'prewarm_settle', 'receiver', 'rx_pause',
                                                               'ready', 'run'):
                    self.sess.request_exit('app-closed')
                if not self.sess.done:
                    self.sess.step(now)
                if self.sess.done:
                    reason = self.sess.exit_reason or ''
                    self.log('session over: %s' % reason)
                    self.save_report()
                    if self.cfg['UNIT_LOGS'] == 1 and not self.fake:
                        self.kernel_since()
                    done_sess = self.sess
                    self.sess = None
                    if self.x25 is not None:
                        self.x25.session_over(done_sess, now)
                    self.after_session(done_sess, now)
                    if reason == 'no-certificate':
                        self.core.fail('no-certificate')
                        self.set_word('error', 'The car did not answer the iPhone check.')
                    else:
                        self.core.session_over(now, reason)
            elif self.quitting:
                if self.port_device_t is not None:
                    self.log('leaving with the port in device mode (a restart returns it to host)')
                break
            elif self.port_busy() or self.port_device_t is not None:
                pass                        # no new session while the port is being handed back / cycled
            elif self.core.state != 'error' or self.core.want_start:
                if self.core.tick(now, self.sim or self.phone_present()) == 'start':
                    self.sess = Session(self, now)
                    self.log('session start (in front: %s)' % self.fg)
            self.port_tick(now)
            self.ram_guard(now)
            self.view_events()
            if self.trial is not None:
                self.trial.tick(now)
            if self.x25 is not None:
                self.x25.tick(now)
            if self.trial is not None and self.trial.active():
                self.set_word('test', self.trial.text(now))
            elif self.x25 is not None and self.x25.active():
                self.set_word('test', self.x25.text(now))
            elif self.sess is None and not self.quitting:
                if self.port_device_t is not None:
                    self.set_word('replug')
                elif self.core.state == 'error':
                    pass                    # the error text was set where it happened
                else:
                    self.set_word(self.core.word(), self.reason_text())
            elif self.sess is not None and self.sess.step_name in Session.TEARDOWN:
                self.set_word('closing')
            elif self.sess is not None and not self.sess.video:
                self.set_word('connecting')
            elif self.sess is not None and self.sess.video:
                self.set_word('live')
            self.wake.wait(TICK)
        self.set_word('closing')
        if read_pid(self.pidfile) == os.getpid():
            try:
                os.remove(self.pidfile)
            except OSError:
                pass
        self.log('engine end')
        self.say('bye')
        return 0

    def reason_text(self):
        if self.core.state != 'ended':
            return ''
        r = self.core.reason or ''
        return {'link-lost': 'The USB link was lost.', 'phone-silent': 'The iPhone stopped answering.',
                'phone-teardown': 'The iPhone ended CarPlay.', 'receiver-died': 'CarPlay stopped.',
                'roleswitch-ended': 'The USB link ended.',
                'phone-lost-in-prewarm': 'The iPhone left the USB port.'}.get(r, '')


def main(argv):
    if len(argv) != 6:
        sys.stderr.write(__doc__)
        return 2
    try:
        wid = int(argv[3])
        w, h = int(argv[4]), int(argv[5])
    except ValueError:
        sys.stderr.write('bad wid / size\n')
        return 2
    return Engine(argv[1], argv[2], wid, w, h).run()


if __name__ == '__main__':
    sys.exit(main(sys.argv))
