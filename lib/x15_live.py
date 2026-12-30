# -*- coding: utf-8 -*-
"""Excursion 15 (CarPlay card v2): the receiver, its health watch and the exit policy.
Head unit, Python 2.6 (also Python 3 for the host tests). Spec: docs/31 section 5.3.

    x15_live.py run <report-dir> <seconds> <ready-file> <state-dir>        car: excursion 8's run()
    x15_live.py sim <report-dir> <seconds> <sim-dir> [--die-after N]      emulator / host

Live15 is excursion 14's Live (native decrypt, VideoOut FIFO, touch over UDP 47014) with:
  status   $X15_STATUS written 4 times a second as key=value lines (state, link, phone, ages,
           counters, t_left, exit, ...) for the viewer's strip and the launcher
  health   once a second: ncm0 carrier/bytes, frames, /feedback age, event-channel sends, stalls
           -> health.csv (+ health.txt every 5 s). A carrier drop is logged with the kernel uptime
           and a forensic snapshot (dmesg, lsusb, ifconfig, interrupts, top); carrier not 1 for
           $X15_LINK_GRACE s -> exit "link-lost". No /feedback for $X15_PHONE_SILENT_EXIT s (after
           the first one) -> exit "phone-silent"
  exit     every exit reason goes through $X15_TMP/exit_request (first writer wins); the receiver
           watches it, shows "ending", and stops (RST-close of every socket, x8 Receiver.stop);
           x8_receiver.run() then leaves its iAP2 and net loops early (x6 STOP_REQUESTED hook)
  keys     "K <next|prev|playpause> <1|0>" and "J <detents>" from x15_keys.py on UDP
           $X15_KEYS_PORT: media buttons (HID uuid 2) and, with X15_JOG=swipe, a synthetic swipe
No live audio (audio packets are still saved), no media-button test.
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import fcntl
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(HERE)
_PLAT = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(_ROOT), 'g80-platform')
for _p in (HERE, os.path.join(_PLAT, 'sdk', 'python', 'g80guide')):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
import x15_common as common  # noqa: E402
import x14_live as L14  # noqa: E402
import x15_guide as G  # noqa: E402

X8 = L14.X8
A = X8.A
MUSIC = None                 # the music relay (music_relay()), for the SETUP hook and key lines "M 0|1"
SIRI = None                  # two-way voice and the wheel's buttons (siri_start()), for the SETUP hook and "S 0|1"
RX = []                      # the receiver, once there is one
SHARE = []                   # with a launcher that shares the sound out: cp_share.Share
AUTO_S = 30.0                # music this soon after the phone's session came up, without a touch, began by itself
CALLS = None                 # the phone's calls (cp_siri.Calls), told over iAP2
HUD_RELAY = None             # the CarPlay -> HUD relay of this receiver (hud_relay()), for key line "H clear"
C = L14.C
BP = L14.BP
dcard = L14.dcard

NUDGE_S = 4.0                        # quiet picture -> forceKeyFrame (video_nudge)
HMI_LOG = '/log_data/log/log.log'    # the HMI's own log (hmi_log_tail.txt is cut from it)

STATUS_ORDER = ['state', 'link', 'link_down_s', 'phone', 'feedback_age', 'frame_age', 'frames', 'kbytes',
                'ev_ok', 'ev_fail', 't_left', 'exit', 'queue', 'stalls', 'last_touch', 'write_busy',
                'guide_state', 'guide_step', 'guide_id', 'guide_text', 'guide_left']
CSV_HEAD = ('t,kuptime,carrier,rx_bytes,tx_bytes,frames,frame_bytes,frame_age,feedbacks,feedback_age,'
            'ev_ok,ev_fail,queue,stall_ms_max,load1')


def _read(p):
    try:
        f = open(p)
        try:
            return f.read().strip()
        finally:
            f.close()
    except (IOError, OSError):
        return None


def link_state(net_root, iface):
    d = os.path.join(net_root, iface)
    if not os.path.isdir(d):
        return {'present': False, 'carrier': None, 'operstate': None, 'rx': None, 'tx': None}
    def num(p):
        v = _read(os.path.join(d, p))
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    return {'present': True, 'carrier': _read(os.path.join(d, 'carrier')),
            'operstate': _read(os.path.join(d, 'operstate')),
            'rx': num('statistics/rx_bytes'), 'tx': num('statistics/tx_bytes')}


def _safe(s):
    return ''.join([c if c.isalnum() or c in '-_' else '_' for c in str(s)])[:40]


# ------------------------------------------------------------------ stall watch
class GatedLog(object):
    """A report file that takes lines only while the logging window is open (normal use: never).
    x14's touch.txt got a written and flushed line for every touch event, for hours."""

    def __init__(self, f):
        self.f = f

    def write(self, s):
        if A.logging_open():
            self.f.write(s)

    def flush(self):
        if A.logging_open():
            self.f.flush()

    def close(self):
        self.f.close()


class StallWatch(object):
    def __init__(self, path, ms):
        self.path, self.ms = path, ms
        self.count = 0
        self.max_ms = 0.0
        self.window_max = 0.0
        self.quit = False

    def take_window(self):
        m, self.window_max = self.window_max, 0.0
        return m

    def run(self):
        while not self.quit:
            t = time.time()
            time.sleep(0.05)
            late = (time.time() - t - 0.05) * 1000.0
            if late > self.window_max:
                self.window_max = late
            if late > self.max_ms:
                self.max_ms = late
            if late >= self.ms:
                self.count += 1
                common.append_log(self.path, '%.3f %.2f %.0f\n' % (time.time(), common.kuptime(), late))


# ------------------------------------------------------------------ health
class Health(object):
    def __init__(self, rx, outdir, iface, net_root, grace, warn, exit_s):
        self.rx, self.outdir, self.iface, self.net_root = rx, outdir, iface, net_root
        self.grace, self.warn, self.exit_s = grace, warn, exit_s
        self.quit = False
        self.ever_up = False
        self.down_since = None
        self.transitions = []
        self.n_forensics = 0
        self.last = None
        self.last_txt = None
        self.last_sync = time.time()
        self.csv = open(os.path.join(outdir, 'health.csv'), 'a')
        self.csv.write(CSV_HEAD + '\n')
        self.csv.flush()

    def run(self):
        nxt = time.time()
        while not self.quit:
            try:
                self.tick(time.time())
            except Exception:
                import traceback
                A.log('health tick: %s' % traceback.format_exc())
            nxt += 1.0
            d = nxt - time.time()
            if d > 0:
                time.sleep(d)
            else:
                nxt = time.time()

    def stop(self):
        self.quit = True
        try:
            self.csv.flush()
            os.fsync(self.csv.fileno())
            self.csv.close()
        except Exception:
            pass

    def tick(self, now):
        rx = self.rx
        if self.iface == '-':
            ls = {'present': False, 'carrier': None, 'operstate': None, 'rx': None, 'tx': None}
        else:
            ls = link_state(self.net_root, self.iface)
        frame_age = (now - rx.last_frame_t) if rx.last_frame_t else -1
        fb_age = (now - rx.last_feedback_t) if rx.last_feedback_t else -1
        stall = rx.stallw.take_window() if rx.stallw else 0.0
        load1 = (_read('/proc/loadavg') or '').split(' ')[0]
        row = [('%.3f' % now), ('%.2f' % common.kuptime()), ls['carrier'] if ls['carrier'] is not None else '',
               ls['rx'] if ls['rx'] is not None else '', ls['tx'] if ls['tx'] is not None else '',
               rx.frames_total, rx.frame_bytes, '%.2f' % frame_age, rx.fb_n, '%.2f' % fb_age,
               rx.ev_ok, rx.ev_fail, rx.queue_len(), '%.0f' % stall, load1]
        if not self.quit and common.log_open(now):
            try:
                self.csv.write(','.join([str(x) for x in row]) + '\n')
                self.csv.flush()
                if now - self.last_sync >= 5:
                    self.last_sync = now
                    os.fsync(self.csv.fileno())
            except Exception:
                pass
        # five-second summary
        cur = (rx.frames_total, rx.frame_bytes, rx.fb_n, ls['rx'] or 0, ls['tx'] or 0)
        if self.last_txt is None or now - self.last_txt[0] >= 5:
            if self.last_txt is not None:
                p = self.last_txt[1]
                common.append_log(os.path.join(self.outdir, 'health.txt'),
                                   '%.0f frames +%d kbytes +%d feedbacks +%d link %s carrier %s rx +%d tx +%d '
                                   'ev ok %d fail %d stalls %d queue %d\n' % (
                                       now - rx.t0, cur[0] - p[0], (cur[1] - p[1]) // 1024, cur[2] - p[2],
                                       rx.link, ls['carrier'], cur[3] - p[3], cur[4] - p[4], rx.ev_ok, rx.ev_fail,
                                       rx.stallw.count if rx.stallw else 0, rx.queue_len()))
            self.last_txt = (now, cur)
        self.link_policy(now, ls)
        self.phone_policy(now, fb_age)

    def link_policy(self, now, ls):
        rx = self.rx
        if self.iface == '-':
            rx.link = 'unknown'
            return
        up = ls['present'] and ls['carrier'] == '1'
        if up:
            if not self.ever_up:
                self.ever_up = True
                A.log('link: %s carrier 1 (kernel %.2f)' % (self.iface, common.kuptime()))
                self.transitions.append('up@%.2f' % common.kuptime())
            elif rx.link == 'down':
                A.log('link: %s carrier back to 1 after %.1f s (kernel %.2f)' % (
                    self.iface, now - self.down_since, common.kuptime()))
                self.transitions.append('up@%.2f' % common.kuptime())
            rx.link = 'up'
            rx.link_down_s = 0
            self.down_since = None
            return
        if not self.ever_up:
            return                           # not up yet (role switch, phone still configuring)
        if rx.link != 'down':
            why = 'absent' if not ls['present'] else 'carrier%s' % (ls['carrier'],)
            self.down_since = now
            rx.link = 'down'
            k = common.kuptime()
            self.transitions.append('down(%s)@%.2f' % (why, k))
            A.log('link: %s DOWN (%s) at kernel %.2f, receiver %.2f s' % (self.iface, why, k, now - rx.t0))
            rx.write_status()
            self.forensics('link_' + why)
        rx.link_down_s = int(now - self.down_since)
        if now - self.down_since >= self.grace:
            if common.env_str('RIDE_OUT', '0') == '1':
                rx.ride_out()                # the engine keeps the session (port, decoder) and waits
            else:
                rx.begin_exit('link-lost')

    def phone_policy(self, now, fb_age):
        rx = self.rx
        if rx.fb_n == 0:
            rx.phone = 'unknown'
            return
        if fb_age > self.exit_s:
            rx.phone = 'silent'
            if common.env_str('RIDE_OUT', '0') == '1':
                rx.ride_out('phone-silent')          # the engine reconnects; no exit request (the viewer stays)
            else:
                rx.begin_exit('phone-silent')
        elif fb_age > self.warn or rx.ev_fail_run >= 8:
            if rx.phone != 'silent':
                A.log('phone: silent (feedback age %.1f s, event sends failing %d in a row)' % (fb_age, rx.ev_fail_run))
            rx.phone = 'silent'
        else:
            rx.phone = 'ok'

    def forensics(self, why):
        if self.n_forensics >= 3 or common.env_int('FORENSICS', 1, 0, 1) == 0:
            return
        self.n_forensics += 1
        n = self.n_forensics
        t = threading.Thread(target=self._forensics, args=(n, why))
        t.daemon = True
        t.start()

    def _forensics(self, n, why):
        rx = self.rx
        path = os.path.join(self.outdir, 'forensics_%d_%s.txt' % (n, _safe(why)))
        net = os.path.join(self.net_root, self.iface)
        parts = ['forensics %d (%s) at %s, kernel %.2f, receiver %.2f s' % (
            n, why, time.strftime('%H:%M:%S'), common.kuptime(), time.time() - rx.t0),
            'counters: frames %d bytes %d feedbacks %d ev ok %d fail %d (run %d) queue %d link %s phone %s' % (
                rx.frames_total, rx.frame_bytes, rx.fb_n, rx.ev_ok, rx.ev_fail, rx.ev_fail_run,
                rx.queue_len(), rx.link, rx.phone)]
        for cmd in ('dmesg | tail -n 120', 'lsusb -t', 'ls -la /sys/bus/usb/devices',
                    'cat %s/carrier %s/operstate %s/flags' % (net, net, net), 'ifconfig -a',
                    'cat /proc/interrupts', 'cat /proc/loadavg', 'top -b -n 1 | head -20', 'ps | head -40'):
            parts.append('\n===== %s\n%s' % (cmd, common.run_cmd(cmd, 3.0)))
        parts.append('\nkernel uptime at the end: %.2f' % common.kuptime())
        try:
            f = open(path, 'w')
            f.write('\n'.join(parts) + '\n')
            f.close()
        except Exception as e:
            A.log('forensics %s: %r' % (path, e))
        A.log('forensics written: %s' % os.path.basename(path))


def keep_only(fd, top=1024):
    """In the child, before its program starts (Python 2.6 has no pass_fds): of our open files it gets only
    `fd` and 0-2. cpstream once kept the receiver's ports: after a receiver was killed on a dead link the
    next ones could not bind them."""
    for n in range(3, top):
        if n != fd:
            try:
                fcntl.fcntl(n, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
            except (IOError, OSError):
                pass


# ------------------------------------------------------------------ the receiver
class Live15(L14.Live):
    def __init__(self, outdir, store, signer=None, cert=None, port=5000, lib=None, tmpdir=None,
                 fifo=None, status=None, touch_port=None, keys_port=None):
        # Everything set_status / write_status / on_frame read must exist before Live.__init__,
        # which calls set_status('waiting') and starts threads.
        self.tmpdir = tmpdir or common.env_str('TMP', '/tmp/g80x15')
        self.x15_lock = threading.Lock()
        self.state_word = 'waiting'
        self.exiting = False
        self.exit_reason_mem = None
        self.x15_stopped = False
        self.frames_total = 0
        self.frame_bytes = 0
        self.last_frame_t = None
        self.op5_total = 0
        self.fb_n = 0
        self.last_feedback_t = None
        self.ev_ok = self.ev_fail = self.ev_fail_run = 0
        self.last_ev_ok_t = None
        self.link = 'unknown'
        self.link_down_s = 0
        self.phone = 'unknown'
        self.last_touch_s = ''
        self.native = None                       # cpstream Popen (queue_len reads it during __init__)
        self.native_stats = {}
        self.nudge_t = 0.0                       # last forceKeyFrame sent because the picture went quiet
        self.nudges = 0
        self.health = None
        self.stallw = None
        self.end_at = common.env_float('END_AT', 0.0) or None
        self.jog = common.env_str('JOG', 'none')
        self.jog_axis = common.env_str('JOG_AXIS', 'v')
        self.last_swipe = 0.0
        self.jog_count = 0
        self.knob_lock = threading.Lock()
        self.knob_select = False
        self.knob_home = False
        self.knob_back = False
        self.knob_tilt = (0, 0)
        self.knob_tilt_gen = 0
        X8.KNOB_HID = (self.jog == 'knob')
        X8.PRIMARY_INPUT = 1 if self.jog == 'knob' else 0
        self.input_path = os.path.join(outdir, 'input.txt')
        self.guide = None
        self.guide_done_t = None
        self.jog_log_off = None                  # jog-leak probe: HMI log offset at the jog step
        self.hmi_log = common.env_str('HMI_LOG', HMI_LOG)
        self.last_media = ''
        self.status_path = status or common.env_str('STATUS', os.path.join(self.tmpdir, 'status'))
        lib = common.env_str('LIB', '-') if lib is None else lib
        fifo = fifo or common.env_str('FIFO', os.path.join(self.tmpdir, 'video.fifo'))
        touch_port = common.env_int('TOUCH_PORT', common.PORT_TOUCH) if touch_port is None else touch_port
        L14.Live.__init__(self, outdir, store, signer, cert, port, lib=lib, fifo=fifo, status=self.status_path,
                          touch_port=touch_port, audio_cmd='', audio_dev='-', button_at=0)
        self.request_hook = self.on_request
        self.audio_open = self.music_open
        self.tile_done = None
        if lib and lib != '-' and self.decrypt is not L14.dcard.python_decrypt:
            try:                                  # event/control channels through libcpchacha too
                nat = L14.dcard.Native(lib)
                X8.AEAD = (nat.encrypt, nat.decrypt)
            except Exception as e:
                A.log('native channel crypto: %r; pure Python' % (e,))
        self.note('x15_channel_crypto', 'native' if X8.AEAD else 'python')
        # native data plane (cpstream, docs/13 section 20.5): the screen stream never enters Python
        X8.MAX_FPS = common.env_int('MAX_FPS', 30, 10, 60)
        # the picture size asked of the phone (/info displays + touch HID range); the card keeps 1280x720,
        # the Apps CarPlay app asks for its window's shape (1280x624 for 1280x627, apps/specs/80 4.3)
        X8.SCREEN_H = L14.TOUCH_H = common.env_int('PHONE_H', common.PHONE_H, 480, 720)
        self.note('x15_phone_size', '%dx%d' % (X8.SCREEN_W, X8.SCREEN_H))
        # normal use may run for hours: only the first LOG_SECS are logged (launcher: X15_LOG_UNTIL)
        A.LOG_UNTIL = common.log_until()
        self.touch_log = GatedLog(self.touch_log)     # a line per touch event: only while logging
        self.native_exe = common.env_str('CPSTREAM', '-')
        self.native_queue = common.env_int('NATIVE_QUEUE', 4, 1, 60)
        # an access unit delimiter after every picture, so the parser hands on a still screen's last
        # picture at once (docs/47 section 7); off by default until the car shows MIX takes it
        self.native_aud = common.env_int('NATIVE_AUD', 0, 0, 1)
        self.native_save = common.env_int('NATIVE_SAVE_KB', 3072, 0, 65536) * 1024
        if not self.native_save:
            # normal use (NATIVE_SAVE_KB=0): no saved stream bytes on the Python path either. It
            # kept 6 MB per extra screen stream in the RAM report, and /tmp is a 20 MB tmpfs: full
            # after 3 streams, and then every state file write failed (e2e E10, 2026-11-29)
            X8.SCREEN_CAPTURE_MAX = 0
            self.audio_save_packets = 0
            if not self.audio_cmd:
                # and no decrypted sound: with the audio relay off every spoken direction was kept in
                # the RAM report (up to 8 MB each), so a dozen of them filled /tmp
                self.audio_hook = None
        self.fifo_path = fifo
        if self.native_exe != '-' and os.path.exists(self.native_exe):
            self.stream_takeover = self.native_takeover
        self.note('x15_data_plane', 'native %s' % self.native_exe if self.stream_takeover else 'python')
        self.note('x15_max_fps', X8.MAX_FPS)
        self.keys_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.keys_sock.bind(('127.0.0.1', common.env_int('KEYS_PORT', common.PORT_KEYS) if keys_port is None else keys_port))
        self.keys_sock.settimeout(0.5)
        self.keys_port = self.keys_sock.getsockname()[1]
        self.stallw = StallWatch(os.path.join(outdir, 'stalls.txt'), common.env_float('STALL_MS', 150.0, 10, 10000))
        self.health = Health(self, outdir, common.env_str('LINK_IFACE', 'ncm0'),
                             common.env_str('NET_ROOT', '/sys/class/net'),
                             common.env_float('LINK_GRACE', 6.0, 1, 60),
                             common.env_float('PHONE_SILENT_WARN', 8.0, 1, 600),
                             common.env_float('PHONE_SILENT_EXIT', 25.0, 1, 600))
        self.note('x15_config', 'tmp %s link %s grace %.0f silent %.0f/%.0f jog %s/%s end_at %s' % (
            self.tmpdir, self.health.iface, self.health.grace, self.health.warn, self.health.exit_s,
            self.jog, self.jog_axis, self.end_at))
        if common.env_int('GUIDE', 1, 0, 1) == 1:
            exit_test = common.env_str('EXIT_TEST', 'back')
            steps = G.session_script(common.env_int('STRICT', 0, 0, 1) == 1,
                                     G.parse_caps(common.env_str('GUIDE_CAPS', '')), exit_test,
                                     common.env_float('FREE_USE_SECS', 20.0, 0, 120))
            self.guide = G.Guide(steps, log=A.log, time_scale=common.env_float('TIME_SCALE', 1.0, 0.01, 1.0))
            self.note('x15_guide', '%d steps: %s' % (len(steps), ','.join([x.id for x in steps])))
        self.spawn(self.key_loop)
        self.spawn(self.status_loop)
        self.spawn(self.exit_watch)
        self.spawn(self.health.run)
        self.spawn(self.stallw.run)

    # -- native data plane
    def native_takeover(self, conn, scid, label):
        end = time.time() + 1.5                   # a new stream right after the old one: let that one end
        while self.native is not None and self.native.poll() is None and time.time() < end and not self.quit:
            time.sleep(0.05)
        if self.native is not None and self.native.poll() is None:
            A.log('%s: cpstream already runs for another stream; this one is read in Python' % label)
            return False
        key = X8.stream_keys(self.shared or bytearray(32), scid)[0]
        stats = os.path.join(self.tmpdir, 'cpstream_%s.txt' % label)
        cmd = [self.native_exe, '--fd', str(conn.fileno()), '--key', X8.hx(key).replace(' ', ''),
               '--fifo', self.fifo_path, '--stats', stats, '--max-queue', str(self.native_queue)]
        if self.native_aud:
            cmd += ['--aud', '1']
        if self.native_save:
            cmd += ['--save', os.path.join(self.outdir, 'streams', 'screen_%s.bin' % label),
                    '--save-max', str(self.native_save)]
        kw = {'stdout': subprocess.PIPE}
        if sys.version_info[0] >= 3:
            kw['pass_fds'] = (conn.fileno(),)
        else:
            kw['preexec_fn'] = lambda: keep_only(conn.fileno())
        self.native = subprocess.Popen(cmd, **kw)
        self.native_stats_path = stats
        # the viewer signals cpstream (SIGUSR1) before it starts a new decoder on the FIFO (docs/47 s8)
        common.write_atomic(os.path.join(self.tmpdir, 'cpstream.pid'), '%d\n' % self.native.pid)
        if self.video_t0 is None:
            self.set_status('session')
        A.log('%s: cpstream pid %d owns the stream (queue cap %d, max %d frames/s)' % (
            label, self.native.pid, self.native_queue, X8.MAX_FPS))
        self.spawn(self.native_reader, self.native, label, conn)
        self.spawn(self.native_poll, self.native)
        return True

    def native_reader(self, proc, label, conn):
        for line in iter(proc.stdout.readline, b''):
            line = line.decode('ascii', 'replace').strip()
            if line == 'VIDEO':
                if self.video_t0 is None:
                    self.video_t0 = time.time()
                    self.note('x14_first_video_s', round(self.video_t0 - self.t0, 2))
                    A.log('%s: first video frame (native)' % label)
                    self.set_status('video')
            elif line.startswith('KF'):
                A.log('cpstream: %s' % line)
                self.spawn(self.request_keyframe)
            elif line:
                A.log('cpstream: %s' % line)
        proc.wait()
        try:
            os.unlink(os.path.join(self.tmpdir, 'cpstream.pid'))
        except OSError:
            pass
        self.native_read_stats()
        X8.close_rst(conn)                        # our copy of the phone's connection
        self.forget(conn)
        A.log('%s: cpstream ended rc %s' % (label, proc.returncode))

    def native_read_stats(self):
        st = common.parse_kv(_read(self.native_stats_path) or '')
        if not st:
            return
        self.native_stats = st
        try:
            self.frames_total = int(st.get('frames', 0))
            self.frame_bytes = int(st.get('bytes', 0))
            self.op5_total = int(st.get('op5', 0))
            last = float(st.get('last_frame', 0))
            self.last_frame_t = last if last > 0 else None
        except ValueError:
            pass

    def native_poll(self, proc):
        while not self.quit and proc.poll() is None:
            self.native_read_stats()
            time.sleep(0.25)

    def native_stop(self):
        p = self.native
        if p is None:
            return
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
            t = time.time()
            while p.poll() is None and time.time() - t < 2.0:
                time.sleep(0.05)
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
        self.native_read_stats()
        st = self.native_stats
        if st:
            self.note('x15_native', 'frames %s bad %s written %s dropped %s resyncs %s kf %s max_queue %s/%s '
                      'write_ms_max %s decrypt_ms avg %s max %s kf_probe %s %sms aud %s' % tuple(st.get(k, '?') for k in (
                          'frames', 'bad', 'written', 'dropped', 'resyncs', 'kf_asks', 'max_queue', 'queue_cap',
                          'write_ms_max', 'decrypt_ms_avg', 'decrypt_ms_max', 'kf_probe', 'kf_probe_ms', 'aud')))

    # -- status
    def queue_len(self):
        if self.native is not None:
            try:
                return int(self.native_stats.get('queue', 0))
            except ValueError:
                return 0
        try:
            return len(self.video.q)
        except Exception:
            return 0

    def set_status(self, word):
        if word in ('ending', 'ended') and getattr(self, 'riding', False):
            word = 'link-down'               # RIDE_OUT: the session goes on in the next receiver
        self.x15_lock.acquire()
        try:
            if self.state_word in ('ending', 'ended') and word != 'ended':
                return
            self.state_word = word
        finally:
            self.x15_lock.release()
        self.write_status()

    def write_status(self):
        now = time.time()
        st = {'state': self.state_word, 'link': self.link, 'link_down_s': self.link_down_s,
              'phone': self.phone,
              'feedback_age': '%.1f' % (now - self.last_feedback_t) if self.last_feedback_t else '-1',
              'frame_age': '%.1f' % (now - self.last_frame_t) if self.last_frame_t else '-1',
              'frames': self.frames_total, 'kbytes': self.frame_bytes // 1024,
              'ev_ok': self.ev_ok, 'ev_fail': self.ev_fail,
              't_left': max(0, int(self.end_at - now)) if self.end_at else '',
              'exit': common.exit_reason(self.tmpdir) or self.exit_reason_mem or '',
              'queue': self.queue_len(), 'stalls': self.stallw.count if self.stallw else 0,
              'last_touch': self.last_touch_s,
              # seconds cpstream's writer is stuck in one FIFO write: a decoder that stopped reading
              # (2026-11-29 road trip: frozen picture, strip green). The viewer restarts it.
              'write_busy': self.native_stats.get('write_busy', '') if self.native is not None else ''}
        g = self.guide.view(now) if self.guide is not None else {'state': 'none', 'step': '', 'id': '', 'text': '', 'left': 0}
        st['guide_state'], st['guide_step'], st['guide_id'] = g['state'], g['step'], g.get('id', '')
        st['guide_text'], st['guide_left'] = g['text'], g['left']
        self.x15_lock.acquire()
        try:
            if not common.write_atomic(self.status_path, common.format_kv(st, STATUS_ORDER)):
                pass
        finally:
            self.x15_lock.release()

    def status_loop(self):
        while not self.quit:
            try:
                self.guide_tick(time.time())
            except Exception:
                import traceback
                A.log('guide tick: %s' % traceback.format_exc())
            try:
                self.video_nudge(time.time())
            except Exception:
                pass
            self.write_status()
            time.sleep(0.25)

    def video_nudge(self, now):
        """The picture went quiet while the phone still answers (2026-11-29 road trip: frozen picture,
        strip green, more often on Waze). Ask for a key frame every NUDGE_S seconds while no frame has
        come for NUDGE_S: a phone that stopped encoding sends a fresh picture, a static screen just
        costs one key frame. Only while the picture is shown (not minimized)."""
        if self.exiting or self.state_word != 'video' or self.last_frame_t is None:
            return
        if common.get_ui_mode(self.tmpdir) != common.UI_ACTIVE:
            return
        if now - self.last_frame_t < NUDGE_S or now - self.nudge_t < NUDGE_S:
            return
        self.nudge_t = now
        self.nudges += 1
        A.log('no picture for %.1f s while the phone answers: asking for a key frame (%d)' % (
            now - self.last_frame_t, self.nudges))
        self.spawn(self.request_keyframe)

    def guide_tick(self, now):
        g = self.guide
        if g is None or self.exiting:
            return
        if not g.started:
            if self.state_word == 'video' and self.video_t0 is not None and now - self.video_t0 >= 3.0:
                g.start(now)
            return
        g.tick(now)
        self.jog_probe(g, now)
        if g.done:
            if self.guide_done_t is None:
                self.guide_done_t = now
            elif now - self.guide_done_t >= 3.0 and not common.exit_reason(self.tmpdir):
                self.begin_exit('guide-end')

    # -- jog-leak probe (2026-11-27): the jog_turn step asks the owner to turn the jog;
    # the viewer grabs the whole screen while it runs (X15_SHOT_STEPS) and the question
    # "did the volume bar show?" follows. Here: remember where the HMI log was when the
    # step began; jog_probe_cut() carves the window out at session end. The step's own
    # outcome is the third measurement: 'detected' = the encoder reached Linux,
    # 'timeout' = the owner turned it and Linux saw nothing (MICOM-side volume).
    def jog_probe(self, g, now):
        if self.jog_log_off is not None or g.done or g.i >= len(g.steps):
            return
        if g.steps[g.i].id != 'jog_turn':
            return
        try:
            self.jog_log_off = (os.path.getsize(self.hmi_log), now)
        except OSError as e:
            self.jog_log_off = (-1, now)
        self.note('x15_jog_probe', 'hmi log offset %s at the jog_turn step' % (self.jog_log_off[0],))

    def jog_probe_cut(self):
        if self.jog_log_off is None:
            return
        off, self.jog_log_off = self.jog_log_off[0], None
        if off < 0:
            return
        out = os.path.join(self.outdir, 'hmi_jog_turn.txt')
        try:
            f = open(self.hmi_log, 'rb')
            f.seek(off)
            data = f.read(400000)
            f.close()
            tmp = out + '.new'
            f = open(tmp, 'wb')
            f.write(data)
            f.close()
            os.rename(tmp, out)
        except OSError as e:
            self.note('x15_jog_probe', 'hmi log window: %r' % (e,))
            return
        self.note('x15_jog_probe', 'hmi log window %d bytes from the jog step' % len(data))

    def guide_feed(self, ev):
        if self.guide is not None and self.guide.started and not self.guide.done:
            try:
                self.guide.feed(ev, time.time())
            except Exception as e:
                A.log('guide feed: %r' % (e,))

    # -- counters
    def on_frame(self, label, scid, op, hdr, body):
        if op == 0:
            self.frames_total += 1
            self.last_frame_t = time.time()
        elif op == 5:
            self.op5_total += 1
        self.frame_bytes += len(body) + 128
        L14.Live.on_frame(self, label, scid, op, hdr, body)

    def send_event(self, plist, quiet=False):
        had = self.event is not None
        ok = L14.Live.send_event(self, plist, quiet)
        if ok:
            self.ev_ok += 1
            self.ev_fail_run = 0
            self.last_ev_ok_t = time.time()
        elif had:
            self.ev_fail += 1
            self.ev_fail_run += 1
        return ok

    def touched(self):
        self.driver_t = time.time()

    def music_by(self):
        """Who started the music (cp_share.py): 'driver', or 'auto' = a ringtone, or the phone itself after the plug-in."""
        up = getattr(self, 'up_t', None)
        if MUSIC is not None and MUSIC.alert:
            return 'auto'
        return 'auto' if up is not None and time.time() - up < AUTO_S and getattr(self, 'driver_t', 0.0) < up else 'driver'

    def touch(self, k, x, y):
        if k == 'D':
            self.touched()
            self.last_touch_s = '>%d,%d' % (x, y)
        L14.Live.touch(self, k, x, y)
        if k == 'D':
            self.guide_feed({'kind': 'touch', 'px': x, 'py': y})

    def music_open(self, meta, key):
        """The phone sets up an audio stream: Siri's or the music relay's port, or None (drained here, as ever).
        The relay is made at the first stream after the menu switched music on, too."""
        port = SIRI.open_stream(meta, key) if SIRI is not None else None
        if port:
            return port
        return music_relay(self).open_stream(meta, key) if music_relay(self) is not None else None

    def music_pause(self):
        """The driver chose another source: Pause on the phone (HID media key 2, press and release)."""
        self.media_tap(2)

    def media_tap(self, index):
        self.send_hid(2, [index])
        time.sleep(0.05)
        self.send_hid(2, [0])

    def wheel(self, name, down):
        """A button of the steering wheel that is CarPlay's now: SEEK (from the launcher), CALL, END (cp_siri.py)."""
        res = ''
        self.touched()
        if name in ('next', 'prev'):             # held = the phone winds, as with the keys on its own headset
            self.send_hid(2, [common.MEDIA_INDEX[name] if down else 0])
        elif name in ('call', 'end') and down and CALLS is not None:
            res = CALLS.key(name)
        if down:
            A.log('wheel: %s %s' % (name, res))

    def tile_play(self, nonce):
        """The CarPlay tile in the car's Home > Media was tapped (the service says it for some seconds): make CarPlay
        the car's source and press Play. Done once for each tap, when the phone can be reached."""
        if not on('MUSIC'):
            return 'audio relay off'
        if nonce == self.tile_done:
            return 'done'
        if not self.siri_ready():
            return 'not ready'
        self.tile_done = nonce
        self.touched()
        m = music_relay(self)
        if m is None or not m.play():            # it does not play yet
            self.media_tap(1)
        return 'play'

    def siri_ask(self, action):
        """requestSiri: 1 = get ready, 2 = button down, 3 = button up."""
        if action == 2:
            self.touched()
        return self.send_event({'type': 'requestSiri', 'params': {'siriAction': action}})

    def siri_ready(self):
        """The phone can be asked for Siri: its event channel is there and the link is up."""
        return (self.event is not None and not self.exiting and not self.quit and self.link != 'down'
                and self.ev_fail_run < 3)

    def on_request(self, method, path, plist):
        p = path.split('?')[0]
        now = time.time()
        types = [s.get('type') for s in plist.get('streams') or []] if plist and 'streams' in plist else None
        if method == 'SETUP' and types is None:
            self.up_t = now                      # the phone's session comes up
        if SIRI is not None and method == 'TEARDOWN':
            SIRI.teardown(types)
        if MUSIC is not None and method == 'TEARDOWN':
            MUSIC.teardown(types)
        elif MUSIC is not None and plist and p.endswith('command'):
            MUSIC.command(plist)
        if p.endswith('feedback'):
            gap = (now - self.last_feedback_t) if self.last_feedback_t else 0.0
            self.fb_n += 1
            self.last_feedback_t = now
            if self.fb_n <= 5 or self.fb_n % 10 == 0:
                A.log('feedback #%d (gap %.2f s)' % (self.fb_n, gap))
        if method == 'TEARDOWN':
            session = not (plist and 'streams' in plist)
            if session and self.frames_total > 0:
                A.log('TEARDOWN of the session after %d frames: leaving in 2 s' % self.frames_total)
                t = threading.Timer(2.0, self.begin_exit, args=('phone-teardown',))
                t.daemon = True
                t.start()
            else:
                A.log('TEARDOWN (%s, %d frames so far): only logged' % (
                    'session' if session else 'streams', self.frames_total))

    # -- media keys and jog
    def key_loop(self):
        while not self.quit:
            try:
                d = self.keys_sock.recv(256)
            except socket.timeout:
                continue
            except Exception:
                if self.quit:
                    break
                time.sleep(0.1)               # one bad moment must not cost the keys for the whole drive
                continue
            parts = d.decode('ascii', 'replace').split()
            res = 'ignored'
            if parts[:1] in (['K'], ['J'], ['N'], ['T']) and parts[1:] != ['reset']:
                self.touched()
            if len(parts) == 3 and parts[0] == 'K' and parts[1] in common.MEDIA_INDEX and parts[2] in ('0', '1'):
                if parts[2] == '1':
                    self.last_media = parts[1]
                rep = [common.MEDIA_INDEX[parts[1]]] if parts[2] == '1' else [0]
                res = 'sent' if self.send_hid(2, rep) else 'NOT SENT'
                self.bump('x15_media_' + parts[1] + ('_down' if parts[2] == '1' else '_up'))
            elif len(parts) == 2 and parts[0] == 'J':
                try:
                    n = int(parts[1])
                except ValueError:
                    n = 0
                self.jog_count += 1
                if self.jog == 'knob':
                    res = self.knob_wheel(n)
                elif self.jog == 'swipe':
                    res = self.jog_swipe(n)
                else:
                    res = 'counted'
            elif len(parts) == 3 and parts[0] == 'N' and parts[1] in ('select', 'back', 'home') and parts[2] in ('0', '1'):
                if self.jog == 'knob':
                    res = self.knob_button(parts[1], parts[2] == '1')
                else:
                    res = 'ignored'
            elif len(parts) == 2 and parts[0] == 'N' and parts[1] == 'reset':
                if self.jog == 'knob':
                    res = self.knob_reset()
                else:
                    res = 'ignored'
            elif len(parts) == 3 and parts[0] == 'T':
                try:
                    tx, ty = int(parts[1]), int(parts[2])
                except ValueError:
                    tx, ty = 0, 0
                if self.jog == 'knob' and tx in (-1, 0, 1) and ty in (-1, 0, 1) and (tx or ty):
                    res = self.knob_nudge(tx, ty)
                else:
                    res = 'ignored'
            elif len(parts) == 4 and parts[0] == 'E':
                ev = {'kind': 'key', 'class': parts[1], 'code': parts[2], 'name': parts[3]}
                if parts[1] == 'media':
                    ev['media'] = self.last_media
                self.guide_feed(ev)
                res = 'guide'
            elif len(parts) == 3 and parts[0] == 'R':
                self.guide_feed({'kind': 'rel', 'code': parts[1], 'value': parts[2]})
                res = 'guide'
            elif len(parts) == 2 and parts[0] == 'H' and parts[1] == 'clear':
                res = hud_clear()
            elif len(parts) == 2 and parts[0] == 'M' and parts[1] in ('0', '1'):
                res = music_set(self, parts[1] == '1')
            elif len(parts) == 3 and parts[:2] == ['M', 'play']:
                res = self.tile_play(parts[2])
            elif len(parts) == 2 and parts[0] == 'V' and parts[1] in ('0', '1'):
                res = navi_set(self, parts[1] == '1')
            elif len(parts) == 3 and parts[:2] == ['V', 'voice'] and parts[2] in ('0', '1'):
                res = navi_voice_set(parts[2] == '1')
            elif len(parts) == 2 and parts[0] == 'S' and parts[1] in ('0', '1'):
                res = siri_set(self, parts[1] == '1')
            elif len(parts) == 3 and parts[0] in ('S', 'V') and parts[1] == 'level' and parts[2].lstrip('-').isdigit():
                res = level_set(parts[0], int(parts[2]))
            common.append_log(self.input_path, '%.3f %s -> %s\n' % (time.time() - self.t0, ' '.join(parts), res))

    def _send_knob_locked(self, wheel=0):
        rep = X8.knob_report(self.knob_select, self.knob_home, self.knob_back,
                             self.knob_tilt[0], self.knob_tilt[1], wheel)
        return self.send_hid(3, rep)

    def knob_wheel(self, detents):
        if detents == 0:
            return 'ignored (0)'
        self.knob_lock.acquire()
        try:
            ok = True
            rem = int(detents)
            while rem:
                step = 127 if rem > 127 else (-127 if rem < -127 else rem)
                ok = self._send_knob_locked(step) and ok
                rem -= step
            ok = self._send_knob_locked(0) and ok
        finally:
            self.knob_lock.release()
        return 'knob wheel %+d' % detents if ok else 'NOT SENT'

    def knob_button(self, which, down):
        self.knob_lock.acquire()
        try:
            if which == 'select':
                self.knob_select = down
            elif which == 'back':
                self.knob_back = down
            elif which == 'home':
                self.knob_home = down
            ok = self._send_knob_locked(0)
        finally:
            self.knob_lock.release()
        return 'knob %s %d' % (which, 1 if down else 0) if ok else 'NOT SENT'

    def knob_nudge(self, tx, ty):
        """Absolute X/Y nudge at +-127 for 80 ms, then rest (iOS ignores the middle 10% deadzone)."""
        self.knob_lock.acquire()
        try:
            self.knob_tilt_gen += 1
            gen = self.knob_tilt_gen
            self.knob_tilt = (tx * 127, ty * 127)
            ok = self._send_knob_locked(0)
        finally:
            self.knob_lock.release()
        t = threading.Timer(0.08, self._knob_tilt_reset, args=(gen,))
        t.daemon = True
        t.start()
        return 'knob tilt %d,%d' % (tx, ty) if ok else 'NOT SENT'

    def _knob_tilt_reset(self, gen):
        if self.quit:
            return
        self.knob_lock.acquire()
        try:
            if gen != self.knob_tilt_gen or self.knob_tilt == (0, 0):
                return
            self.knob_tilt = (0, 0)
            self._send_knob_locked(0)
        finally:
            self.knob_lock.release()

    def knob_reset(self):
        self.knob_lock.acquire()
        try:
            self.knob_tilt_gen += 1
            held = self.knob_select or self.knob_home or self.knob_back or self.knob_tilt != (0, 0)
            self.knob_select = False
            self.knob_home = False
            self.knob_back = False
            self.knob_tilt = (0, 0)
            if not held:
                return 'knob rest'
            ok = self._send_knob_locked(0)
        finally:
            self.knob_lock.release()
        return 'knob reset' if ok else 'NOT SENT'

    def jog_swipe(self, detents):
        now = time.time()
        if self.touch_down is not None:
            return 'ignored (finger down)'
        if now - self.last_swipe < 0.12:
            return 'ignored (too soon)'
        pts = common.swipe_points(detents, axis=self.jog_axis)
        if not pts:
            return 'ignored (0)'
        self.last_swipe = now
        self.spawn(self._swipe, pts)
        return 'swipe %d points' % len(pts)

    def _swipe(self, pts):
        for i, (down, x, y) in enumerate(pts):
            if i:
                time.sleep(0.016)
            if self.quit and down:
                continue                         # always end with the release
            self.send_hid(1, L14.touch_report(down, x, y))
        self.last_swipe = time.time()

    # -- exit
    def begin_exit(self, reason):
        A.LOG_FORCE = True                        # the exit is always logged, window or not
        self.x15_lock.acquire()
        try:
            if self.exiting or self.x15_stopped:
                return False
            self.exiting = True
            self.exit_reason_mem = reason
        finally:
            self.x15_lock.release()
        A.log('EXIT requested: %s (receiver %.1f s)' % (reason, time.time() - self.t0))
        self.set_status('ending')
        common.request_exit(self.tmpdir, reason, 'receiver')

        def later():
            time.sleep(0.3)
            self.stop()
        t = threading.Thread(target=later)
        t.daemon = True
        t.start()
        return True

    def ride_out(self, why='link-lost'):
        """X15_RIDE_OUT=1 (owner, 2026-12-16: ride out a bad cable): the link is lost, but the session is not
        over. This receiver ends without an exit request (status 'link-down', not 'ended', so the viewer and
        its warm decoder stay) and leaves <tmp>/link_lost for the engine, which keeps the port in CarPlay
        mode and starts a fresh receiver for the iPhone's next connection."""
        A.LOG_FORCE = True
        self.x15_lock.acquire()
        try:
            if self.exiting or self.x15_stopped:
                return False
            self.exiting = True
            self.riding = True
            self.exit_reason_mem = why
        finally:
            self.x15_lock.release()
        A.log('%s: riding it out (receiver %.1f s): this receiver ends, the session stays' % (
            why, time.time() - self.t0))
        self.set_status('link-down')
        common.write_atomic(os.path.join(self.tmpdir, 'link_lost'), '%.3f %s\n' % (time.time(), why))

        def later():
            time.sleep(0.3)
            self.stop()
        t = threading.Thread(target=later)
        t.daemon = True
        t.start()
        return True

    def exit_watch(self):
        while not self.quit:
            r = common.exit_reason(self.tmpdir)
            if r and not self.exiting:
                self.guide_feed({'kind': 'exit', 'reason': r})
                self.begin_exit(r)
            time.sleep(0.1)

    def stop(self):
        A.LOG_FORCE = True
        self.x15_lock.acquire()
        try:
            if self.x15_stopped:
                return
            self.x15_stopped = True
            natural = not self.exiting
            self.exiting = True
        finally:
            self.x15_lock.release()
        if natural:
            reason = 'link-lost' if self.link == 'down' else 'timeout'
            self.exit_reason_mem = reason
            if reason == 'link-lost' and common.env_str('RIDE_OUT', '0') == '1':
                # the bad cable guard: a marker for the engine, never an exit request (the viewer stays)
                self.riding = True
                A.log('receiver ends by itself on a lost link: riding it out')
                self.set_status('link-down')
                common.write_atomic(os.path.join(self.tmpdir, 'link_lost'), '%.3f link-lost\n' % time.time())
            else:
                A.log('receiver ends by itself: exit %s' % reason)
                self.state_word = 'ending'
                common.request_exit(self.tmpdir, reason, 'receiver')
        if self.health:
            self.health.stop()
        if self.stallw:
            self.stallw.quit = True
        self.note('x15_frames', self.frames_total)
        self.note('x15_bytes', self.frame_bytes)
        self.note('x15_op5', self.op5_total)
        self.note('x15_feedbacks', self.fb_n)
        self.note('x15_stalls', '%d/%.0f' % (self.stallw.count, self.stallw.max_ms) if self.stallw else '0/0')
        self.note('x15_link', ' '.join(self.health.transitions) if self.health and self.health.transitions else 'none')
        self.note('x15_ev', '%d/%d' % (self.ev_ok, self.ev_fail))
        self.note('x15_nudges', self.nudges)
        if self.jog == 'knob':
            self.knob_reset()
        self.note('x15_exit', common.exit_reason(self.tmpdir) or self.exit_reason_mem)
        self.note('x15_jog', self.jog_count)
        if self.guide is not None:
            res = self.guide.results()
            common.write_atomic(os.path.join(self.outdir, 'guide.txt'), G.format_results(res))
            self.note('x15_guide_result', ' '.join(['%s:%s' % (r['id'], r['outcome']) for r in res]))
        self.jog_probe_cut()
        self.native_stop()
        self.set_status('ended')
        L14.Live.stop(self)
        try:
            self.keys_sock.close()
        except Exception:
            pass
        self.write_status()


def live15_factory(outdir, store, chip, cert, port):
    rx = Live15(outdir, store, chip, cert, port)
    RX[:] = [rx]
    if MUSIC is not None:
        MUSIC.pause = rx.music_pause             # the relay is older than the receiver (it asks at iAP2 time)
    siri_start(rx)
    keep_start(rx)
    return rx


# ------------------------------------------------------------------ simulated phone
def cloexec(sock):
    """EMULATOR ONLY (the sim phone lives in the receiver's process): the phone's own socket ends
    must not leak into cpstream (Python 2.6 Popen close_fds=False passes every fd on). A leaked
    client end kept the stream open after the sim closed it, so cpstream never saw EOF and every
    later loop of the clip fell back to the Python path (e2e E10, 2026-11-29)."""
    try:
        import fcntl
        fd = sock.fileno()
        fcntl.fcntl(fd, fcntl.F_SETFD, fcntl.fcntl(fd, fcntl.F_GETFD) | fcntl.FD_CLOEXEC)
    except Exception:
        pass


class SimPhone15(L14.SimPhone):
    """Excursion 14's simulated phone plus the /feedback heartbeat of a real one (POST /feedback
    every 2 s on a second plaintext connection: one request at a time per socket), and die_after:
    after N seconds frames and feedback stop and nothing else is sent (a dead phone; no TEARDOWN)."""

    def __init__(self, rx, simdir, outdir, seconds, fps=30.0, loops=0, die_after=None, feedback_every=2.0,
                 encrypt=None):
        L14.SimPhone.__init__(self, rx, simdir, outdir, seconds, fps=fps, loops=loops, audio_secs=0, encrypt=encrypt)
        self.die_after = die_after
        self.feedback_every = feedback_every
        self.feedbacks = 0
        self.t_start = time.time()

    def dead(self):
        return self.die_after is not None and time.time() - self.t_start >= self.die_after

    def over(self, t_end):
        return time.time() >= t_end or self.quit or self.rx.quit or self.dead()

    def feedback_loop(self):
        try:
            fb = X8._Phone(self.rx.port)
        except Exception:
            return
        while not (self.quit or self.rx.quit or self.dead()):
            try:
                fb.req('POST', '/feedback')
                self.feedbacks += 1
            except Exception:
                break
            end = time.time() + self.feedback_every
            while time.time() < end and not (self.quit or self.rx.quit or self.dead()):
                time.sleep(0.05)
        try:
            fb.s.close()
        except Exception:
            pass

    def run(self):
        rx = self.rx
        rx.shared = self.shared
        self.t_start = time.time()
        t_end = self.t_start + self.seconds
        ph = X8._Phone(rx.port)
        cloexec(ph.s)
        st, b = ph.req('SETUP', '/sim', BP.dumps({'timingProtocol': 'NTP', 'features': ['mainBuffered']}),
                       'application/x-apple-binary-plist')
        sess = BP.loads(b)
        ev = socket.create_connection(('::1', sess['eventPort']))
        cloexec(ev)
        ev.settimeout(0.5)
        ph.req('RECORD', '/sim')
        erk, ewk = X8.event_keys(self.shared)
        self.evch = X8.Channel(ewk, erk)
        t = threading.Thread(target=self.event_loop, args=(ev,))
        t.daemon = True
        t.start()
        t = threading.Thread(target=self.feedback_loop)
        t.daemon = True
        t.start()
        loop = 0
        while not self.over(t_end) and (self.loops == 0 or loop < self.loops):
            try:
                st, b = ph.req('SETUP', '/sim', BP.dumps({'streams': [{'type': 110, 'streamConnectionID': self.scid}]}),
                               'application/x-apple-binary-plist')
                port = BP.loads(b)['streams'][0]['dataPort']
                sc = socket.create_connection(('::1', port))
                cloexec(sc)
            except Exception:
                break
            nxt = time.time()
            for hdr, op, body in dcard.frames(self.capture):
                if self.over(t_end):
                    break
                try:
                    sc.sendall(C.B(hdr) + C.B(body))
                except Exception:
                    break
                if op == 0:
                    nxt += 1.0 / self.fps
                    d = nxt - time.time()
                    if d > 0:
                        time.sleep(d)
            time.sleep(0.3)
            try:
                sc.close()
            except Exception:
                pass
            loop += 1
        self.loops_done = loop
        while time.time() < t_end and not self.quit and not rx.quit:      # hold (or play dead)
            time.sleep(0.2)
        if not self.dead() and not rx.quit:
            try:
                ph.req('TEARDOWN', '/sim')
            except Exception:
                pass
        try:
            ph.s.close()
            ev.close()
        except Exception:
            pass


def hud_relay():
    """X15_HUD=1: the CarPlay -> HUD relay (apps/carplay/cp_hud.py, docs/43), or None. Never raises:
    a missing module or can0 must not cost the CarPlay session."""
    if common.env_str('HUD', '0') != '1':
        return None
    try:
        p = os.path.dirname(HERE)
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
        import cp_hud
        iface = common.env_str('HUD_IFACE', 'can0')
        prof = cp_hud.load_profile(common.env_str('HUD_PROFILE', '').split(os.pathsep))
        if prof.get('_unknown'):
            A.log('hud: unknown profile keys %s' % ','.join(prof['_unknown']))
        street = cp_hud.TpHelper(log=A.log) if prof.get('street') else None   # next street on the HUD (cp_tp.py)
        relay = cp_hud.Relay(lambda: cp_hud.CanSocket(iface, cp_hud.rx_ids(prof)), prof, metric=common.env_str('HUD_METRIC', '0') == '1',
                             log=A.log, street=street)
        relay.map_card = os.path.exists(common.env_str('MAP_APP', '/navi/Bin/AppNavi'))
        relay.run_timer()
        A.log('hud: relay on (%s)' % iface)
        return relay
    except Exception as e:
        A.log('hud: relay unavailable: %r' % (e,))
        return None


def hud_clear():
    """The driver's "Clear navi arrow" (CarPlay's MENU menu, via the engine's key line "H clear"): the relay
    clears the HUD and dumps its recent history into X15_HUD_DUMP (Documents/carplay). Never raises."""
    relay = HUD_RELAY
    if relay is None:
        return 'no hud relay'
    try:
        res = relay.user_clear(common.env_str('HUD_DUMP', '') or None)
    except Exception as e:
        res = 'failed %r' % (e,)
    A.log('hud: driver clear -> %s' % res)
    return res


NO_RELAY = [False]           # it could not be made: not tried again at every stream


def on(name):
    """A sound switch: MUSIC (all of the phone's sound), NAVI (directions over the car's source), SIRI (voice button)."""
    return os.environ.get('X15_' + name, '0') == '1'


def shared():
    """The launcher's hand on the car's sound (cp_share.Share), when it shares it out (X15_AUDIO=1); else None.
    The relay is older than the receiver, so who started the music is asked from the receiver that is there by then."""
    if not on('AUDIO'):
        return None
    try:
        import cp_share
        if not SHARE:
            SHARE.append(cp_share.make(lambda: RX[0].music_by() if RX else 'driver', A.log))
            SHARE[0].press = lambda name, down: RX and RX[0].wheel(name, down)      # SEEK
        return SHARE[0]
    except Exception as e:
        A.log('share: unavailable, the sound is taken unasked: %r' % (e,))
        return None


def share(part):
    """The relay's or Siri's hand on the car's sound asks the launcher first."""
    s = shared()
    if s is not None:
        import cp_share
        cp_share.attach(s, part)


def buttons(hold_ms):
    """For cp_siri.make: the launcher holds the wheel's buttons (X15_WHEEL=1), or None: lib/cpkeys does."""
    s = shared() if on('WHEEL') else None
    if s is None:
        return None
    import cp_share
    return lambda up: cp_share.Wheel(s, up, hold_ms)


def music_relay(rx=None):
    """MUSIC or NAVI on: the relay (cp_music.py, spec 80 section 11), made once per receiver; else None. Never
    raises: without it the session is as it was, silent."""
    global MUSIC
    if MUSIC is not None or NO_RELAY[0] or not (on('MUSIC') or on('NAVI')):
        return MUSIC
    try:
        p = os.path.dirname(HERE)
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
        import cp_can
        import cp_music

        def can():
            return cp_can.CanSocket(common.env_str('HUD_IFACE', 'can0'), [cp_music.CLUSTER_ID])
        MUSIC = cp_music.make(common.env_str('CPAUDIO', '-'), common.env_str('MUSIC_DEV', 'hw:0,1'),
                              pause=lambda: rx and rx.music_pause(), can=can, log=A.log,
                              hold_s=common.env_float('MUSIC_HOLD', 15.0, 2, 600),
                              outdir=common.env_str('TMP', '/tmp/g80x15'), on=on('MUSIC'), navi=on('NAVI'),
                              voice=os.environ.get('X15_NAVI_VOICE', '1') != '0',
                              level=common.env_int('NAVI_LEVEL', 0, -12, 12))
        NO_RELAY[0] = MUSIC is None
        if MUSIC is not None:
            share(MUSIC)
            A.log('music: relay made (music %d, directions %d)' % (on('MUSIC'), on('NAVI')))
    except Exception as e:
        A.log('music: relay unavailable: %r' % (e,))
        NO_RELAY[0] = True
    return MUSIC


def music_set(rx, want):
    """The MENU switch, live. Switched on it is used from the phone's next stream (pause and play)."""
    os.environ['X15_MUSIC'] = '1' if want else '0'
    if MUSIC is not None:
        MUSIC.set(want)
    voice_set(rx)
    return 'music %s' % ('on' if want else 'off')


def navi_set(rx, want):
    """The MENU switch, live: directions over the car's own source."""
    os.environ['X15_NAVI'] = '1' if want else '0'
    if MUSIC is not None:
        MUSIC.set_navi(want)
    voice_set(rx)
    return 'directions %s' % ('on' if want else 'off')


def navi_voice_set(want):
    """The MENU switch, live: CarPlay's own directions, spoken or silent."""
    os.environ['X15_NAVI_VOICE'] = '1' if want else '0'
    if MUSIC is not None:
        MUSIC.set_voice(want)
    return 'CarPlay directions %s' % ('on' if want else 'off')


def level_set(which, db):
    """The MENU's volumes, live: 'S' Siri and calls, 'V' CarPlay's directions; dB."""
    db = max(-12, min(12, db))
    os.environ['X15_SIRI_LEVEL' if which == 'S' else 'X15_NAVI_LEVEL'] = str(db)
    to = SIRI if which == 'S' else MUSIC
    if to is not None:
        to.set_level(db)
    return '%s %+d dB' % ('Siri' if which == 'S' else 'directions', db)


def calls_start(outdir):
    """CALL_KEYS=1: the phone's calls over iAP2, for CALL and END on the wheel; before the first identification. What it
    declares was never seen accepted by a phone and may cost the whole session, so a fuse (call_keys.txt beside the
    settings) says how far the first try came: "sent" and nothing after it, or "rejected" = never tried again."""
    global CALLS
    if CALLS is not None or not on('CALL_KEYS') or not outdir:
        return
    import cp_siri
    import x6_carplay as X6
    fuse = os.path.join(outdir, 'call_keys.txt')

    def note(word):
        if word == 'sent' and _read(fuse) == 'works':
            return
        f = open(fuse, 'w')
        f.write(word + '\n')
        f.close()

    def send(msgid, body):
        if X6.IDENTIFIED[0] != 'calls':
            return False
        X6.OUTBOX.append((msgid, body))
        return True
    was = _read(fuse)
    if was not in (None, '', 'works'):
        A.log('calls: CALL and END stay the car\'s: the try before this one ended with "%s" (%s)' % (was, fuse))
        return
    CALLS = cp_siri.Calls(send)
    CALLS.note = note
    X6.CALL_STATE, X6.CALL_STATE_BODY = CALLS.on_iap2, CALLS.start_body()
    X6.CALL_CONTROL, X6.CALL_TRIED = True, note


def wheel_wants(ready=lambda: False):
    """What the wheel's buttons are for now (cpkeys)."""
    out = {'media': 0, 'call': 0}
    if MUSIC is not None:
        out['media'] = int(MUSIC.holds())
    if CALLS is not None:
        import x6_carplay as X6
        took = X6.IDENTIFIED[0] == 'calls'
        if took and CALLS.note is not None and ready():
            CALLS.note('works')                  # the whole session came up with it
            CALLS.note = None
        out['call'] = int(took and CALLS.busy())
        if MUSIC is not None:
            MUSIC.show(CALLS.ringing())
    return out


def siri_start(rx):
    """Two-way voice and the wheel's buttons (cp_siri.py, spec 80 section 12) for this receiver, when any of the sound
    switches is on; else None. Never raises: without it the buttons stay the car's and Siri is as silent as before."""
    global SIRI
    if not (on('SIRI') or on('MUSIC') or on('NAVI')) or SIRI is not None:
        return SIRI
    try:
        p = os.path.dirname(HERE)
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
        import cp_siri
        hold_ms = common.env_int('SIRI_HOLD_MS', 500, 200, 900)
        SIRI = cp_siri.make(common.env_str('CPSIRI', '-'), common.env_str('CPKEYS', '-'), rx.siri_ask, rx.siri_ready,
                            speech=lambda on: MUSIC is not None and MUSIC.speech(on), log=A.log,
                            hold_ms=hold_ms, wheel=buttons(hold_ms),
                            duplex=common.env_int('SIRI_DUPLEX', 0, 0, 1),
                            outdir=common.env_str('TMP', '/tmp/g80x15'),
                            on=on('SIRI'), sound=on('SIRI') or on('MUSIC'), extra=lambda: wheel_wants(rx.siri_ready), press=rx.wheel,
                            level=common.env_int('SIRI_LEVEL', 0, -12, 12))
        if SIRI is not None:
            share(SIRI)
        A.log('siri: %s' % ('on' if SIRI is not None else 'not available'))
    except Exception as e:
        A.log('siri: unavailable: %r' % (e,))
    return SIRI


def voice_set(rx):
    if SIRI is not None:
        SIRI.set(on('SIRI'), on('SIRI') or on('MUSIC'))
    else:
        siri_start(rx)


def siri_set(rx, want):
    """The MENU switch, live."""
    os.environ['X15_SIRI'] = '1' if want else '0'
    voice_set(rx)
    return 'siri %s' % ('on' if want and SIRI is not None else 'not available' if want else 'off')


def siri_stop():
    if SIRI is not None:
        SIRI.stop()
        A.log(SIRI.summary())
        keep_now()


def music_stop():
    if MUSIC is not None:
        MUSIC.stop()
        A.log(MUSIC.summary())
        keep_now()


class Kept(object):
    """A part's events (times and levels, no sound, no words) in a small file on the card, this session's first, then the earlier
    ones. Written while the session runs, too: when CarPlay is closed or the car switched off, the launcher leaves us 2 s, and up to 1.11.1
    the files were written after the helpers had ended, which takes longer: most sessions left nothing."""
    CAP = 64 * 1024

    def __init__(self, path):
        self.path, self.head, self.old, self.mark = path, None, b'', None
        self.lock = threading.Lock()

    def save(self, events):
        self.lock.acquire()
        try:
            for _ in range(5):
                try:
                    events = list(events)
                    break
                except RuntimeError:                     # a line came in meanwhile
                    pass
            if not isinstance(events, list) or not events or (len(events), events[-1]) == self.mark:
                return
            if self.head is None:
                self.head = time.strftime('%Y-%m-%d %H:%M:%S')
                try:
                    f = open(self.path, 'rb')
                    self.old = f.read(self.CAP)
                    f.close()
                except (IOError, OSError):
                    pass
            new = ('---- %s\n%s\n' % (self.head, '\n'.join(events))).encode('utf-8', 'replace')
            f = open(self.path + '.new', 'wb')
            f.write((new + self.old)[:self.CAP].rsplit(b'\n', 1)[0] + b'\n')
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.rename(self.path + '.new', self.path)
            self.mark = (len(events), events[-1])
        except Exception as e:                           # a full or pulled card never stops the session
            A.log('%s: not written: %r' % (self.path, e))
        finally:
            self.lock.release()


KEPT = {}
KEEP_S = 60.0                # so much of a session is lost at most when the power goes


def keep_now():
    d = common.env_str('HUD_DUMP', '')
    for name, part in (('siri', SIRI), ('music', MUSIC), ('guidance', HUD_RELAY)):
        if d and part is not None:
            path = os.path.join(d, name + '_last.txt')
            KEPT.setdefault(path, Kept(path)).save(part.facts if name == 'guidance' else part.events)


def keep_run(rx):
    """Every minute, and at once when the session is to end, before anything is closed."""
    at = time.time() + KEEP_S
    while not (rx.quit or rx.exiting):
        time.sleep(0.1)
        if time.time() >= at:
            keep_now()
            at = time.time() + KEEP_S
    keep_now()


def keep_start(rx):
    t = threading.Thread(target=keep_run, args=(rx,))
    t.daemon = True
    t.start()


def hud_sim(relay, stop):
    """Emulator: a simulated phone's route guidance (cp_hud.DEMO_DRIVE, looped) through the real
    parameter encoding and x6's parser, into the relay - as x6.iap2_session would hand it over."""
    import cp_hud
    import x6_carplay as X6

    def through_wire(msgid, plist):
        relay.on_iap2(msgid, X6.parse_params(cp_hud.wire_params(plist)))

    class _Feed(object):
        def on_iap2(self, msgid, plist):
            through_wire(msgid, plist)

        def tick(self):
            relay.tick()
    loops = 0
    while not stop():
        cp_hud.play(_Feed(), stop=stop)
        loops += 1
        A.log('hud sim: drive %d done' % loops)
        t = time.time() + 3
        while time.time() < t and not stop():
            time.sleep(0.1)
    relay.on_iap2('end', [])


def sim(outdir, seconds, simdir, die_after=None):
    A.LOGF = open(os.path.join(outdir, 'x8_receiver.txt'), 'a')
    A.FSYNC = True
    if 'X15_LINK_IFACE' not in os.environ:
        os.environ['X15_LINK_IFACE'] = '-'
    A.log('x15 sim start, %ds, sim dir %s, die after %r' % (seconds, simdir, die_after))
    for d in ('rtsp', 'pairing', 'streams'):
        p = os.path.join(outdir, d)
        if not os.path.isdir(p):
            os.makedirs(p)
    store = X8.Store(os.path.join(outdir, 'sim_state'))
    rx = Live15(outdir, store, None, None, port=0)
    if rx.end_at is None and os.environ.get('X15_END_AT', '') != '0':     # 0 = unlimited normal use: no countdown
        rx.end_at = time.time() + seconds
    rx.start()
    lib = common.env_str('LIB', '-')
    enc = None
    if lib != '-':
        try:
            enc = dcard.Native(lib).encrypt
        except Exception as e:
            A.log('sim: native encrypt unavailable: %r' % (e,))
    ph = SimPhone15(rx, simdir, outdir, seconds, die_after=die_after, encrypt=enc)
    global HUD_RELAY
    relay = hud_relay()
    HUD_RELAY = relay
    if relay is not None:
        th = threading.Thread(target=hud_sim, args=(relay, lambda: ph.quit or rx.quit))
        th.daemon = True
        th.start()
    music_relay(rx)                      # as with a phone: the sound and the buttons are asked for (share_emulator_e2e.sh)
    siri_start(rx)
    keep_start(rx)
    try:
        ph.run()
    except Exception:
        import traceback
        A.log('sim phone crashed: %s' % traceback.format_exc())
    ph.quit = True
    rx.stop()
    siri_stop()
    music_stop()
    if relay is not None:
        th.join(5)
        relay.stop()
        A.log(relay.stats())
    state = dict([('x8_' + k, v) for k, v in rx.state.items()])
    state['sim_loops'] = getattr(ph, 'loops_done', 0)
    state['sim_feedbacks'] = ph.feedbacks
    state['sim_phone_events'] = ','.join(sorted(set([str(e[0]) for e in ph.events])))
    X8._finish(state)
    return 0


if __name__ == '__main__':
    a = sys.argv[1:]
    if len(a) >= 5 and a[0] == 'run':
        _relay = hud_relay()
        HUD_RELAY = _relay
        if _relay is not None:
            import x6_carplay as _X6
            _X6.ROUTE_GUIDANCE = _relay.on_iap2
        try:
            calls_start(common.env_str('HUD_DUMP', ''))
        except Exception as _e:
            A.log('calls: unavailable: %r' % (_e,))
        if music_relay() is not None:
            import cp_music as _cm
            import x6_carplay as _X6
            _X6.NOW_PLAYING, _X6.NOW_PLAYING_BODY = MUSIC.on_iap2, _cm.start_body()
        try:
            _rc = X8.run(a[1], int(a[2]), a[3], a[4], factory=live15_factory)
        finally:
            siri_stop()
            music_stop()
        if _relay is not None:
            _relay.stop()
            A.log(_relay.stats())
        sys.exit(_rc)
    if len(a) >= 4 and a[0] == 'sim':
        die = None
        if '--die-after' in a:
            die = float(a[a.index('--die-after') + 1])
        sys.exit(sim(a[1], int(a[2]), a[3], die))
    sys.stderr.write(__doc__)
    sys.exit(2)
