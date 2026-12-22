# -*- coding: utf-8 -*-
"""Excursion 15 viewer: the CarPlay window, the exit strip, the decoder and touch.
Head unit, Python 2.6 + PyGTK; the pure parts also run under Python 3 for the host tests.
Spec: docs/31 section 5.4.

    x15_view.py <out-dir> <seconds>

Environment: X15_TMP, X15_FIFO, X15_STATUS, X15_TOUCH_PORT, X15_DECODER (auto|mix|xv|x, first rung),
X15_STRIP_H (0 = no strip: normal use), X15_VIDEO_MAP (scale|crop), X15_PREWARM_CLIP, X15_PREWARM_SECS,
X15_SHOT_STEPS (guide steps to grab the whole screen during - the jog-leak probe),
X15_SHOT_EVERY (s), X15_SHOT_MAX (per step).

  window  popup 1280x720 at +0+0 holding two sibling drawing areas that never overlap:
          the video area 1280 x (720 - STRIP_H) (its X window is the MIX sink's WID) and the
          strip below it: EXIT button (left 220 px, red), the status / guide instruction
          (26 px bold, one line), the countdown, "BACK = exit" and the last mapped touch.
          STRIP_H=0 (normal use, 2026-11-29): no strip, the video area is the whole 1280x720 and
          the launch stages show in its middle until the picture covers them
  touch   active pointer grab; presses in the video area go to the phone as D/M/U lines (UDP
          127.0.0.1:47014, phone coordinates); presses in the strip never reach the phone, the
          EXIT button writes the exit request "button"
  decoder gst-launch-0.10 reading the FIFO (mix -> xv -> x ladder in the emulator only; on the
          car the single chosen rung, no software fallback - findings.md F18; restart = drain + "K")
  leaves  on <tmp>/exit_request (checked every 100 ms), status ended + 3 s, or its own budget
  persist ui_mode suspended: decoder stopped, then the window destroyed (not just hidden); resumed:
          a brand-new window whose map starts the decoder. A decoder that stops reading the FIFO
          (status write_busy >= 4 s) is restarted (DecoderStall)
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import errno
import fcntl
import os
import signal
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

FAST_FAIL_S = 8.0
MAX_STARTS = 6
RUNGS = ['mix', 'xv', 'x']
EMU_MARKER = '/etc/g80emu-shim'    # SHIMS.md R6: the shim manifest, present only in the
                                   # emulator guest (no EMGD GPU there, R1 - MIX cannot run)
PIPE_HEAD = ['fdsrc', 'fd=0', '!', 'h264parse', '!', 'video/x-h264,stream-format=byte-stream,alignment=au', '!']
STRIP_TEXT_MAX = 55


def decoder_rungs(first, emulated):
    """The ladder for a DECODER setting (host-tested).

    2026-11-27, findings.md F18: the software rungs are unusable on the head unit -
    ffdec_h264 1280x720 saturates the 2-thread Atom (load1 5+, one FIFO write 0.5 s,
    the queue resyncs and drops most frames) and the xv sink window is created
    1280x720, covering the exit strip and fighting our popup (the "flashing" screen).
    On the car the ladder therefore never falls back to software: a MIX that cannot
    run ends the run with exit 'no-decoder' (strip and BACK still work) instead of a
    picture that hides the exit. The emulator guest has no MSVDX (SHIMS.md R1), so
    there the full mix -> xv -> x ladder stays - without it every e2e scenario would
    exit 'no-decoder' because MIX cannot start under QEMU. xv/x stay available on the
    car only by explicit DECODER (manual override, still no fallback past it).
    """
    if first == 'auto' or first not in RUNGS:
        first = 'mix'
    if emulated:
        return RUNGS[RUNGS.index(first):]
    return [first]


class StepShots(object):
    """The jog-leak probe's grab decision (host-tested, 2026-11-27): whole-screen grabs
    while a watched guide step runs (the owner turns the jog; the HMI volume bar, if it
    is an X window, lands in the picture), plus one fade grab after the step (the bar
    fades slowly). run_view takes the shots this names; the receiver's hmi_jog_turn.txt
    and the step's own outcome (detected = the encoder reached Linux) complete it."""

    def __init__(self, steps, every=1.5, max_n=10, after_s=2.0):
        self.steps = set(steps)
        self.every, self.max_n, self.after_s = float(every), int(max_n), float(after_s)
        self.step = None
        self.n = 0
        self.last = None               # None -> grab at once on step entry
        self.after_t = None
        self.after_done = False

    def tick(self, step_now, now):
        """The file name to grab now (or None). step_now = the status' guide_step."""
        if step_now in self.steps:
            if self.step != step_now or self.after_t is not None:   # (re-)entry resets
                self.step, self.n, self.last = step_now, 0, None
                self.after_t, self.after_done = None, False
            if self.n < self.max_n and (self.last is None or now - self.last >= self.every):
                self.last = now
                name = '%s_%02d.xwd.gz' % (step_now, self.n)
                self.n += 1
                return name
            return None
        if self.step is not None and self.after_t is None:
            self.after_t = now + self.after_s
        if self.after_t is not None and not self.after_done and now >= self.after_t:
            self.after_done = True
            return '%s_after.xwd.gz' % self.step
        return None


def gst_cmd(rung, wid, vw, vh):
    cnt = ['identity', 'name=cnt', 'silent=true', '!']   # silent: no per-frame line into the card's gst_*.txt
    scale = ['videoscale', '!', 'video/x-raw-yuv,width=%d,height=%d' % (vw, vh), '!']
    if rung == 'mix':
        tail = ['MixVideoDecoderH264', '!'] + cnt + ['MixVideoSink', 'sync=false', 'WID=%d' % wid]
    elif rung == 'xv':
        tail = ['ffdec_h264', '!'] + cnt + scale + ['xvimagesink', 'sync=false']
    else:
        tail = ['ffdec_h264', '!'] + cnt + scale + ['ffmpegcolorspace', '!', 'ximagesink', 'sync=false']
    return ['gst-launch-0.10', '-v'] + PIPE_HEAD + tail


# ------------------------------------------------------------------ pointer -> phone / exit button
class PointerRouter(object):
    def __init__(self, layout, send, on_exit):
        self.layout, self.send, self.on_exit = layout, send, on_exit
        self.down = False
        self.armed = False
        self.exited = False
        self.last = None                  # phone coordinates of the last line sent
        self.last_t = 0.0
        self.pending = None
        self.last_touch = ''
        self.n = {'D': 0, 'M': 0, 'U': 0, 'ignored': 0, 'strip': 0}

    def _out(self, k, p):
        self.n[k] += 1
        self.send('%s %d %d' % (k, p[0], p[1]))

    def _video_point(self, x, y):
        cx, cy = self.layout.clamp_video(x, y)
        kind, px, py = self.layout.hit(cx, cy)
        return (px, py)

    def press(self, x, y, now):
        if int(x) == 0 and int(y) == 0:
            self.n['ignored'] += 1                  # touch-cleanup sentinel (docs/30 section 1.2)
            return
        kind, a, b = self.layout.hit(x, y)
        if kind == 'video':
            self.down = True
            self.last = (a, b)
            self.last_t = now
            self.pending = None
            self.last_touch = '%d,%d>%d,%d' % (int(x), int(y), a, b)
            self._out('D', self.last)
        elif kind == 'strip':
            self.n['strip'] += 1
            self.armed = self.layout.is_exit_button(a, b)
            self.send('S %d %d' % (int(x), int(y)))        # logged by the receiver, never sent to the phone
        else:
            self.n['ignored'] += 1

    def motion(self, x, y, now):
        if not self.down:
            return
        p = self._video_point(x, y)
        if p == self.last:
            self.pending = None
            return
        if now - self.last_t >= 0.016:
            self.last, self.last_t, self.pending = p, now, None
            self._out('M', p)
        else:
            self.pending = p

    def release(self, x, y, now):
        if self.down:
            p = self._video_point(x, y)
            if self.pending is not None and self.pending != p:
                self._out('M', self.pending)
                self.last = self.pending
            self.pending = None
            if p != self.last:
                self._out('M', p)
                self.last = p
            self.down = False
            self._out('U', self.last)
            return
        if self.armed:
            self.armed = False
            kind, a, b = self.layout.hit(x, y)
            if kind == 'strip' and self.layout.is_exit_button(a, b) and not self.exited:
                self.exited = True
                self.on_exit('button')

    def flush(self, now):
        if self.down and self.pending is not None and now - self.last_t >= 0.016:
            self.last, self.last_t, p = self.pending, now, self.pending
            self.pending = None
            self._out('M', p)

    def close(self):
        if self.down:
            if self.pending is not None:
                self._out('M', self.pending)
                self.last = self.pending
                self.pending = None
            self.down = False
            self._out('U', self.last)


# ------------------------------------------------------------------ decoder lifecycle
def drain_fd(fd):
    if fd is None:
        return 0
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
    n = 0
    try:
        while True:
            d = os.read(fd, 65536)
            if not d:
                break
            n += len(d)
    except OSError as e:
        if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
            pass
    fcntl.fcntl(fd, fcntl.F_SETFL, fl)
    return n


KICK_SETTLE_S = 0.05      # cpstream's writer finishes the unit it is writing, then writes nothing until the IDR


def kick_cpstream(tmp, log=None):
    """SIGUSR1 to the cpstream whose pid the receiver wrote to <tmp>/cpstream.pid (only if that pid is
    still a cpstream). True when signalled."""
    try:
        pid = int(open(os.path.join(tmp, 'cpstream.pid')).read().strip())
        if b'cpstream' not in open('/proc/%d/cmdline' % pid, 'rb').read():
            return False
        os.kill(pid, signal.SIGUSR1)
    except (IOError, OSError, ValueError):
        return False
    if log is not None:
        log('cpstream %d told: new decoder' % pid)
    return True


class DecoderManager(object):
    """spawn(rung, n, fd) -> a Popen-like object (poll, pid, returncode, send_signal, kill)."""

    def __init__(self, fifo_fd_open, spawn, rungs, send, log, clock=time.time, sleep=time.sleep, kick=None):
        self.fifo_fd_open, self.spawn_fn = fifo_fd_open, spawn
        self.kick = kick                    # tells the data plane a new decoder starts (cpstream SIGUSR1)
        self.rungs = list(rungs) or ['x']
        self.send, self.log, self.clock, self.sleep = send, log, clock, sleep
        self.fd = None
        self.proc = None
        self.rung = None
        self.starts = 0
        self.started = 0.0
        self.state = 'idle'                 # idle running none stopped
        self.none_since = None
        self.results = []

    def start(self):
        if self.state in ('none', 'stopped'):
            return False
        if self.starts >= MAX_STARTS or not self.rungs:
            self.state = 'none'
            self.none_since = self.clock()
            self.log('no decoder left (starts %d, rungs %r)' % (self.starts, self.rungs))
            self.results.append('decoder=none')
            return False
        if self.fd is None:
            self.fd = self.fifo_fd_open()
        if self.starts > 0:
            # first the data plane drops its queue and waits for an IDR (SPS/PPS in front of it), then
            # the FIFO is drained: the new decoder never starts on P-frames (docs/47 section 8)
            if self.kick is not None and self.kick():
                self.sleep(KICK_SETTLE_S)
            self.log('drained %d bytes from the FIFO; asking for a keyframe' % drain_fd(self.fd))
            self.send('K')
        self.starts += 1
        self.rung = self.rungs[0]
        self.proc = self.spawn_fn(self.rung, self.starts, self.fd)
        self.started = self.clock()
        self.state = 'running'
        self.log('decoder %d: %s (pid %s)' % (self.starts, self.rung, getattr(self.proc, 'pid', '?')))
        return True

    def pid(self):
        return getattr(self.proc, 'pid', '') if self.proc is not None else ''

    def suspend(self):
        """Minimized (persistence): stop the decoder process, keep the FIFO fd. The caller drains
        the FIFO while suspended so the receiver's data plane never blocks."""
        if self.state in ('none', 'stopped', 'suspended'):
            return
        was_running = self.state == 'running'
        if was_running:
            self.stop()
        self.proc = None
        self.state = 'suspended'
        self.log('decoder suspended')

    def resume(self):
        """Back from minimized: the next start() drains the FIFO and asks for a keyframe. The start
        budget is reset, so any number of minimize/resume cycles is fine."""
        if self.state != 'suspended':
            return False
        self.state = 'idle'
        self.starts = 1 if self.starts else 0
        return True

    def restart(self):
        """A stalled decoder (alive, not reading): stop it and start the same rung again (FIFO drained,
        key frame asked). The start budget is reset like on resume, so a long drive never runs out."""
        if self.state != 'running':
            return False
        self.stop()
        self.results.append('%s:stall-restart' % self.rung)
        self.state = 'idle'
        self.starts = 1
        return self.start()

    def watchdog(self, now=None):
        if self.state != 'running' or self.proc is None:
            return
        if self.proc.poll() is None:
            return
        now = self.clock() if now is None else now
        ran = now - self.started
        self.log('decoder %s exited rc %r after %.1f s' % (self.rung, self.proc.returncode, ran))
        self.results.append('%s:rc%r:%.0fs' % (self.rung, self.proc.returncode, ran))
        self.proc = None
        if ran < FAST_FAIL_S and len(self.rungs) > 1:
            self.rungs.pop(0)
        if self.starts >= MAX_STARTS:
            self.state = 'none'
            self.none_since = now
            self.results.append('decoder=none')
            self.log('decoder: six starts used; none left')
            return
        self.start()

    def stop(self):
        st, self.state = self.state, 'stopped'
        p = self.proc
        if p is None or p.poll() is not None:
            return
        try:
            p.send_signal(signal.SIGINT)
        except OSError:
            pass
        end = self.clock() + 3.0
        while p.poll() is None and self.clock() < end:
            self.sleep(0.1)
        if p.poll() is None:
            self.log('decoder ignored SIGINT for 3 s: SIGKILL')
            try:
                p.kill()
            except OSError:
                pass
            self.results.append('%s:killed' % self.rung)
        else:
            self.results.append('%s:stopped' % self.rung)


class DecoderStall(object):
    """Frozen picture with a green strip (road trip 2026-11-29, sooner on Waze than Apple Maps): the
    decoder process is alive but has stopped reading the FIFO, so cpstream's writer sits in one
    write() (its stats: write_busy). check() says when to restart it: stuck >= stall_s, the decoder
    has run settle_s (start-up), and the last restart is gap_s ago (a decoder that stalls at once
    again is not restarted in a tight loop). A decoder that reads but shows nothing is not seen here."""

    def __init__(self, stall_s=4.0, settle_s=8.0, gap_s=20.0):
        self.stall_s, self.settle_s, self.gap_s = stall_s, settle_s, gap_s
        self.last = None
        self.count = 0

    def check(self, now, running_for, write_busy):
        if running_for < self.settle_s or write_busy < self.stall_s:
            return False
        if self.last is not None and now - self.last < self.gap_s:
            return False
        self.last = now
        self.count += 1
        return True


# ------------------------------------------------------------------ Annex-B and the pre-warm clip
def _nal_starts(data):
    """[(start_code_offset, payload_offset)] of every NAL unit."""
    out = []
    i = 0
    n = len(data)
    while True:
        j = data.find(b'\x00\x00\x01', i)
        if j < 0 or j + 3 > n:
            break
        sc = j - 1 if j > 0 and data[j - 1:j] == b'\x00' else j
        out.append((sc, j + 3))
        i = j + 3
    return out


def split_annexb_units(data):
    """Access units, each ending with the VCL NAL(s) of one picture; SPS/PPS/SEI/AUD go with the
    picture that follows. A slice whose first_mb_in_slice is 0 starts a new picture."""
    data = bytes(data)
    starts = _nal_starts(data)
    units = []
    cur_start = None
    have_vcl = False
    for k in range(len(starts)):
        sc, pl = starts[k]
        if pl >= len(data):
            continue
        t = bytearray(data[pl:pl + 2])
        typ = t[0] & 0x1f
        vcl = typ in (1, 5)
        first_mb0 = vcl and len(t) > 1 and (t[1] & 0x80) != 0
        if have_vcl and (not vcl or first_mb0):
            units.append(data[cur_start:sc])
            cur_start = None
            have_vcl = False
        if cur_start is None:
            cur_start = sc
        if vcl:
            have_vcl = True
    if have_vcl and cur_start is not None:
        units.append(data[cur_start:])
    return units


class Prewarm(threading.Thread):
    """Feeds the black clip into the FIFO at 30 frames/s for <secs> (looping), then stops."""

    def __init__(self, fifo_fd, clip_path, secs, log, sleep=time.sleep, clock=time.time):
        threading.Thread.__init__(self)
        self.daemon = True
        self.fd, self.clip_path, self.secs, self.log = fifo_fd, clip_path, secs, log
        self.sleep, self.clock = sleep, clock
        self.state = 'running'
        self.units_written = 0
        self.error = None

    def run(self):
        try:
            try:
                f = open(self.clip_path, 'rb')
                data = f.read()
                f.close()
                units = split_annexb_units(data)
                if not units:
                    raise ValueError('no pictures in %s' % self.clip_path)
                end = self.clock() + self.secs
                i = 0
                while self.clock() < end:
                    u = units[i % len(units)]
                    done = 0
                    while done < len(u):
                        done += os.write(self.fd, u[done:])
                    self.units_written += 1
                    i += 1
                    self.sleep(1.0 / 30)
                self.log('prewarm: %d pictures written in %.1f s' % (self.units_written, self.secs))
            except Exception as e:
                self.error = repr(e)
                self.log('prewarm stopped: %r' % (e,))
        finally:
            self.state = 'done'


# ------------------------------------------------------------------ the GTK part (head unit / emulator)
def run_view(outdir, seconds):
    import gtk
    import gobject
    import cairo
    import xraise

    tmp = common.env_str('TMP', '/tmp/g80x15')
    fifo = common.env_str('FIFO', os.path.join(tmp, 'video.fifo'))
    status_path = common.env_str('STATUS', os.path.join(tmp, 'status'))
    port = common.env_int('TOUCH_PORT', common.PORT_TOUCH)
    first = common.env_str('DECODER', 'mix')
    emulated = os.path.exists(EMU_MARKER)
    rungs = decoder_rungs(first, emulated)
    strip_h = common.env_int('STRIP_H', 48, 0, 96)
    if 0 < strip_h < 32:
        strip_h = 32                               # 0 = no strip (normal use); otherwise 32-96
    exit_hint = common.exit_hint(common.env_int('JOG_EXIT_ON', 0, 0, 1) == 1,
                                 common.env_int('PERSIST', 0, 0, 1) == 1)
    persist = common.env_int('PERSIST', 0, 0, 1) == 1
    layout = common.Layout(strip_h=strip_h, map_mode=common.env_str('VIDEO_MAP', 'scale'))
    shots = StepShots([x for x in common.env_str('SHOT_STEPS', '').split(',') if x],
                      every=common.env_float('SHOT_EVERY', 1.5, 0.4, 5.0),
                      max_n=common.env_int('SHOT_MAX', 10, 2, 40))
    W, VH, SH = layout.screen_w, layout.video_h, layout.strip_h
    clip = common.env_str('PREWARM_CLIP', '')
    pre_secs = common.env_float('PREWARM_SECS', 4.0, 1, 10)
    logf = open(os.path.join(outdir, 'view.txt'), 'a')
    t0 = time.time()

    def log(msg):
        if not (common.log_open() or 'RESULT' in msg):
            try:
                ending = st.get('quit') or st.get('exit_seen') or st.get('ended_t')
            except NameError:                      # st is set up after the first log lines
                ending = False
            if not ending:
                return                             # normal use: only the first LOG_SECS are logged
        logf.write('[%7.2f] %s\n' % (time.time() - t0, msg))
        logf.flush()

    usock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(line):
        try:
            usock.sendto(line.encode('ascii'), ('127.0.0.1', port))
        except Exception as e:
            log('touch send: %r' % (e,))

    def on_exit(why):
        log('EXIT button tapped')
        common.request_exit(tmp, why, 'viewer')
        st['exit_seen'] = True

    router = PointerRouter(layout, send, on_exit)
    xw = xraise.X()
    base = set(xw.children())
    stall = DecoderStall()
    st = {'status': {}, 'desc': None, 'video_t': None, 'shot': False, 'grab': False, 'ticks': 0, 'sinkwins': {},
          'quit': False, 'ended_t': None, 'bad_shot': False, 'prewarm': None, 'exit_seen': False,
          'ui': common.UI_ACTIVE, 'resumed': False, 'foreign': set(), 'built_t': 0.0}
    # the window is rebuilt on every resume (see suspend_view): everything reads it from here
    ui = {'win': None, 'area': None, 'strip': None}

    def open_fifo():
        return os.open(fifo, os.O_RDWR)            # never EOF, never blocks on open

    def spawn(rung, n, fd):
        cmd = gst_cmd(rung, ui['area'].window.xid, W, VH)
        if common.log_open():
            out = open(os.path.join(outdir, 'gst_%d_%s.txt' % (n, rung)), 'w')
            out.write('PIPELINE: %s\n' % ' '.join(cmd))
            out.flush()
        else:                                      # past the logging window (normal use: always)
            out = open(os.devnull, 'w')
        return subprocess.Popen(cmd, stdin=fd, stdout=out, stderr=out)

    dec = DecoderManager(open_fifo, spawn, rungs, send, log, kick=lambda: kick_cpstream(tmp, log))

    black = gtk.gdk.Color(0, 0, 0)
    mask = gtk.gdk.BUTTON_PRESS_MASK | gtk.gdk.BUTTON_RELEASE_MASK | gtk.gdk.POINTER_MOTION_MASK

    def center_text(cr, text, y, size, rgb, bold=True):
        cr.select_font_face('Sans', 0, 1 if bold else 0)
        cr.set_font_size(size)
        ext = cr.text_extents(text)
        cr.set_source_rgb(*rgb)
        cr.move_to(max(10, (W - ext[2]) / 2.0 - ext[0]), y)
        cr.show_text(text)

    STAGE_RGB = {'ok': (0.45, 0.88, 0.50), 'warn': (0.98, 0.78, 0.30), 'bad': (1.0, 0.42, 0.42)}

    def on_area_expose(widget, event):
        s = st['status'].get('state', '')
        if s == 'video' and dec.rung == 'mix':
            return True                       # the sink paints this window (overlay colour key)
        cr = widget.window.cairo_create()
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        if s == 'video':
            return True
        if SH > 0:
            cr.set_source_rgb(0.85, 0.88, 0.92)
            cr.select_font_face('Sans', 0, 1)
            cr.set_font_size(34)
            cr.move_to(80, 300)
            cr.show_text('Apple CarPlay test (card 15)')
            return True
        # no strip (normal use, 2026-11-29): the launch stages show in the middle of the screen until
        # the phone's picture covers them
        d = st['desc'] or {'level': 'warn', 'text': 'Starting'}
        center_text(cr, 'Apple CarPlay', 280, 48, (0.92, 0.93, 0.95))
        text = d['text']
        if len(text) > STRIP_TEXT_MAX:
            text = text[:STRIP_TEXT_MAX - 3] + '...'
        center_text(cr, text, 370, 34, STAGE_RGB.get(d['level'], STAGE_RGB['warn']))
        center_text(cr, 'BACK or HOME hides CarPlay. Unplug the iPhone to end.', 450, 26, (0.62, 0.64, 0.68), False)
        return True

    COLORS = {'ok': (0.10, 0.45, 0.18), 'warn': (0.62, 0.45, 0.05), 'bad': (0.70, 0.08, 0.08)}

    def on_strip_expose(widget, event):
        d = st['desc'] or {'level': 'warn', 'text': 'Starting', 'countdown': ''}
        cr = widget.window.cairo_create()
        cr.set_operator(cairo.OPERATOR_SOURCE)       # write alpha = 1 everywhere (see the colormap note)
        cr.set_source_rgba(0.05, 0.05, 0.05, 1.0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        # EXIT button
        cr.set_source_rgb(0.85, 0.05, 0.05)
        cr.rectangle(0, 0, common.EXIT_BUTTON_W, SH)
        cr.fill()
        cr.set_source_rgb(1, 1, 1)
        cr.select_font_face('Sans', 0, 1)
        cr.set_font_size(min(32, SH - 12))
        cr.move_to(62, SH / 2 + 11)
        cr.show_text('EXIT')
        # status / instruction
        r, g, b = COLORS.get(d['level'], COLORS['warn'])
        cr.set_source_rgb(r, g, b)
        cr.rectangle(228, 0, 872, SH)
        cr.fill()
        cr.set_source_rgb(1, 1, 1)
        cr.set_font_size(max(26, min(30, SH - 14)))
        text = d['text']
        if len(text) > STRIP_TEXT_MAX:
            text = text[:STRIP_TEXT_MAX - 3] + '...'
        cr.move_to(240, SH / 2 + 10)
        cr.show_text(text)
        # countdown, BACK = exit, last touch
        cr.set_source_rgb(1, 1, 1)
        cr.set_font_size(24)
        cr.move_to(1110, 22)
        cr.show_text(d.get('countdown') or '')
        cr.select_font_face('Sans', 0, 0)
        cr.set_font_size(12)
        cr.move_to(1110, SH - 14)
        cr.show_text(exit_hint)
        cr.move_to(1110, SH - 3)
        cr.show_text(router.last_touch)
        return True

    def ev_xy(event):
        ox, oy = 0, 0
        w = ui['win']
        if w is not None and w.window is not None:
            ox, oy = w.window.get_origin()
        return event.x_root - ox, event.y_root - oy

    def on_press(widget, event):
        if event.button == 1:
            x, y = ev_xy(event)
            router.press(x, y, time.time())
        return True

    def on_motion(widget, event):
        x, y = ev_xy(event)
        router.motion(x, y, time.time())
        return True

    def on_release(widget, event):
        if event.button == 1:
            x, y = ev_xy(event)
            router.release(x, y, time.time())
        return True

    def on_map(widget, event):
        if widget is not ui['win']:
            return False                      # a window already dropped by suspend_view
        grab()
        if dec.state == 'idle':
            dec.start()
            if clip and not st['resumed'] and os.path.exists(clip):
                try:
                    wfd = os.open(fifo, os.O_WRONLY)       # its own file description (drain's
                    st['prewarm'] = Prewarm(wfd, clip, pre_secs, log)   # O_NONBLOCK never hits it)
                    st['prewarm'].start()
                    log('prewarm: feeding %s for %.0f s' % (clip, pre_secs))
                except OSError as e:
                    log('prewarm: %r' % (e,))
        return False

    def build_window():
        """A fresh popup: at the start and on every resume. A brand-new window maps on top like the
        first start did (docs/32 finding 3: a re-shown window can come back under the app it covered)."""
        win = gtk.Window(gtk.WINDOW_POPUP)
        win.set_default_size(W, layout.screen_h)
        win.move(0, 0)
        win.modify_bg(gtk.STATE_NORMAL, black)
        win.add_events(mask)
        fixed = gtk.Fixed()
        area = gtk.DrawingArea()
        area.set_size_request(W, VH)
        area.modify_bg(gtk.STATE_NORMAL, black)
        area.add_events(mask)
        fixed.put(area, 0, 0)
        widgets = [win, area]
        strip = None
        if SH > 0:
            strip = gtk.DrawingArea()
            strip.set_size_request(W, SH)
            strip.modify_bg(gtk.STATE_NORMAL, black)
            strip.add_events(mask)
            # Experiment, off by default: an ARGB (32-bit) strip like the factory apps that draw over
            # video (WA_TranslucentBackground). Not needed: the 24-bit strip was readable over MIX on
            # the car (owner, 2026-11-26; docs/13 section 20.5).
            rgba = None
            if common.env_int('STRIP_ARGB', 0, 0, 1) == 1:
                try:
                    rgba = strip.get_screen().get_rgba_colormap()
                    if rgba is not None:
                        strip.set_colormap(rgba)
                except Exception as e:
                    log('rgba colormap: %r' % (e,))
                    rgba = None
            log('strip visual: %s' % ('ARGB 32-bit' if rgba is not None else 'default (no ARGB visual)'))
            fixed.put(strip, 0, VH)
            strip.connect('expose-event', on_strip_expose)
            widgets.append(strip)
        win.add(fixed)
        area.connect('expose-event', on_area_expose)
        for w in widgets:
            w.connect('button-press-event', on_press)
            w.connect('motion-notify-event', on_motion)
            w.connect('button-release-event', on_release)
        win.connect('map-event', on_map)
        ui['win'], ui['area'], ui['strip'] = win, area, strip
        st['built_t'] = time.time()
        win.show_all()
        win.set_keep_above(True)

    def drop_window():
        """Destroy the popup (suspend). Its X windows - the MIX sink's WID among them - are gone,
        as at the end of a run, which always gave the car's screen back cleanly. A window that is
        only unmapped keeps the sink's drawable alive (OverlayNoClip, docs/30 section 3.1)."""
        win = ui['win']
        if st['grab']:
            gtk.gdk.pointer_ungrab(gtk.get_current_event_time())
            st['grab'] = False
        ui['win'] = ui['area'] = ui['strip'] = None
        if win is not None:
            win.hide()
            win.destroy()
        gtk.gdk.flush()

    def grab():
        win = ui['win']
        if st['grab'] or win is None or win.window is None:
            return
        r = gtk.gdk.pointer_grab(win.window, False, mask)
        st['grab'] = (r == gtk.gdk.GRAB_SUCCESS)
        if st['grab'] or st['ticks'] == 0:
            log('pointer grab: %s' % ('ok' if st['grab'] else r))

    def is_sink(w_):
        """Only the decoder's own windows (xv/x sinks without WID) are moved and raised. Any other new
        window belongs to the car (or to the card's popups) and is left alone: the car run of
        2026-11-27 moved x15_ask.py's window to +0+0 and raised it over the picture."""
        if w_ in st['sinkwins']:
            return True
        if w_ in st['foreign']:
            return False
        if 'gst-launch' in (xw.name(w_) or ''):
            st['sinkwins'][w_] = True
            log('sink window %s' % xw.describe(w_))
            return True
        st['foreign'].add(w_)
        return False

    def keep_on_top():
        win = ui['win']
        mine = win.window.xid if win is not None and win.window is not None else None
        sinks = []
        for w_ in xw.children():
            if w_ in base or w_ == mine:
                continue
            a = xw.attrs(w_)
            if a is None or a.map_state != xraise.IS_VIEWABLE or not is_sink(w_):
                continue
            if a.x != 0 or a.y != 0:
                xw.x.XMoveWindow(xw.d, xraise.Window(w_), 0, 0)
                log('moved sink window 0x%x from +%d+%d to +0+0' % (w_, a.x, a.y))
            sinks.append(w_)
        if win is not None and win.window is not None:
            win.window.raise_()            # the strip stays visible: a sink window covers the video area only
        for w_ in sinks:
            xw.raise_(w_)
        xw.flush()

    def screenshot(name):
        import gzip
        try:
            p = subprocess.Popen(['xwd', '-root', '-silent'], stdout=subprocess.PIPE)
            data = p.communicate()[0]
            g = gzip.open(os.path.join(outdir, name), 'wb', 1)
            g.write(data)
            g.close()
            log('screenshot %s: %d bytes (an overlay does not show in xwd)' % (name, len(data)))
        except Exception as e:
            log('screenshot: %r' % (e,))

    def write_view_status():
        pw = 'off' if st['prewarm'] is None else st['prewarm'].state
        win = ui['win']
        common.write_atomic(os.path.join(tmp, 'view_status'), common.format_kv(
            {'rung': dec.rung or '', 'decoder_pid': dec.pid(), 'grab': 'ok' if st['grab'] else 'fail',
             'prewarm': pw, 'starts': dec.starts,
             'win': '0x%x' % win.window.xid if win is not None and win.window is not None else '',
             'state': dec.state, 'stall_restarts': stall.count},
            ['rung', 'decoder_pid', 'grab', 'prewarm', 'starts', 'win']))

    def suspend_view():
        """Minimized (BACK/HOME/app key): the picture goes away, the phone connection stays. The
        decoder stops first (no video processing; our window still covers the screen meanwhile), then
        the pointer grab is let go and the window is destroyed, not just hidden (drop_window). The
        receiver keeps running; the FIFO is drained in tick()."""
        if st['ui'] == common.UI_SUSPENDED or st['quit']:
            return
        st['ui'] = common.UI_SUSPENDED
        log('minimized: decoder stopped, window destroyed')
        router.close()
        dec.suspend()
        drop_window()
        write_view_status()

    def resume_view():
        """Update pressed again: a new window (its map starts the decoder: FIFO drained, key frame asked)."""
        if st['ui'] == common.UI_ACTIVE or st['quit']:
            return
        st['ui'] = common.UI_ACTIVE
        st['resumed'] = True
        log('resumed: new window, decoder restarting')
        dec.resume()
        build_window()
        keep_on_top()
        grab()
        write_view_status()

    def close_view(why):
        if st['quit']:
            return
        st['quit'] = True
        log('closing (%s)' % why)
        router.close()
        dec.stop()
        if ui['win'] is not None:
            ui['win'].hide()
        gtk.gdk.flush()
        if st['grab']:
            gtk.gdk.pointer_ungrab(gtk.get_current_event_time())
        log('RESULT view decoders=%s touch=%r last_touch=%s sink_windows=%d video_s=%s prewarm=%s stall_restarts=%d exit=%s' % (
            ','.join(dec.results[-20:]) or 'none', router.n, router.last_touch or '-', len(st['sinkwins']),
            '%.1f' % (time.time() - st['video_t']) if st['video_t'] else 'never',
            'off' if st['prewarm'] is None else '%s/%d' % (st['prewarm'].state, st['prewarm'].units_written),
            stall.count, why))
        write_view_status()
        gtk.main_quit()

    def tick():
        st['ticks'] += 1
        now = time.time()
        router.flush(now)
        if st['ticks'] % 2 == 0 and os.path.exists(os.path.join(tmp, 'exit_request')):
            close_view('exit request: %s' % common.exit_reason(tmp))
            return False
        if persist and st['ticks'] % 2 == 1:
            want = common.get_ui_mode(tmp)
            if want == common.UI_SUSPENDED:
                suspend_view()
            else:
                resume_view()
        if st['ui'] == common.UI_SUSPENDED:
            drain_fd(dec.fd)                          # nobody decodes: discard what the receiver writes
        elif dec.state == 'idle' and ui['area'] is not None and ui['area'].window is not None \
                and now - st['built_t'] > 1.5:
            log('no map event 1.5 s after the window was built: starting the decoder')
            dec.start()
        if st['ticks'] % 5 == 0:
            s = common.read_kv(status_path)
            if s.get('state') != st['status'].get('state'):
                log('status %s -> %s' % (st['status'].get('state'), s.get('state')))
                if s.get('state') == 'video' and st['video_t'] is None:
                    st['video_t'] = now
                if s.get('state') == 'ended':
                    st['ended_t'] = now
                if ui['area'] is not None:
                    ui['area'].queue_draw()
            st['status'] = s
            if shots.steps:                       # jog-leak probe: grabs during the watched step
                name = shots.tick(s.get('guide_id', ''), now)
                if name:
                    screenshot(name)
            d = common.describe_status(s)
            if d != st['desc']:
                if d['level'] == 'bad' and not st['bad_shot'] and common.log_open():
                    st['bad_shot'] = True
                    screenshot('screen_bad.xwd.gz')
                st['desc'] = d
                if ui['strip'] is not None:
                    ui['strip'].queue_draw()
                elif ui['area'] is not None and s.get('state') != 'video':
                    ui['area'].queue_draw()       # no strip: the stage text is in the middle
            if st['ui'] == common.UI_ACTIVE:
                keep_on_top()
                grab()
                if dec.state == 'running' and s.get('state') == 'video' and \
                        stall.check(now, now - dec.started, common._num(s, 'write_busy', 0.0, float)):
                    log('decoder stalled: the receiver has been stuck %s s writing to it; restarting (%d)' % (
                        s.get('write_busy'), stall.count))
                    dec.restart()
            dec.watchdog(now)
            if dec.state == 'none' and dec.none_since and now - dec.none_since > 10:
                common.request_exit(tmp, 'no-decoder', 'viewer')
            if st['video_t'] and not st['shot'] and now - st['video_t'] > 10 and st['ui'] == common.UI_ACTIVE \
                    and common.log_open():
                st['shot'] = True
                screenshot('screen_video.xwd.gz')
        if st['ticks'] % 20 == 0:
            write_view_status()
        if now - t0 > seconds or (st['ended_t'] and now - st['ended_t'] > 3):
            close_view('budget' if now - t0 > seconds else 'session ended')
            return False
        return True

    build_window()
    gobject.timeout_add(50, tick)
    log('viewer start: fifo %s, touch port %d, rungs %r, video %dx%d strip %d, map %s, %d s, prewarm %s, step shots %r' % (
        fifo, port, rungs, W, VH, SH, layout.map_mode, seconds, clip or 'off', sorted(shots.steps)))
    gtk.main()
    logf.close()
    return 0


if __name__ == '__main__':
    if len(sys.argv) >= 3:
        sys.exit(run_view(sys.argv[1], float(sys.argv[2])))
    sys.stderr.write(__doc__)
    sys.exit(2)
