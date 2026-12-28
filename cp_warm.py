# -*- coding: utf-8 -*-
"""CarPlay boot prewarmer: warm the MSVDX decoder out of sight in the rear-display half (y = 720).

    cp_warm.py <warm-dir> <clip-path> [prewarm-secs] [prewarm-pics]

Started by cp_service.py (as meego, cwd /) when WARM_AT_BOOT=1. The head unit's X screen is 1280x1440
and the lower 720 rows (y = 720..1439) are the unused rear-display half on a US car; parking CarPlay's
own MixVideoSink window there is car-proven (PARK=1, Excursion 19, docs/47 sections 5-6). This helper
creates its popup window already reparented to the root at (0, 720), feeds the black prewarm clip to
MixVideoDecoderH264 ! MixVideoSink, switches to a silent idle decoder once the chip is warm, and keeps
it parked there (FIFO held open O_RDWR, CPU ~0%) until either:
  * <warm-dir>/release appears (or SIGTERM): CarPlay is starting or WARM_AT_BOOT was turned off
  * the service is gone (a crashed launcher takes it along): our parent is init
  * AppCamera becomes viewable (reverse gear): yield the video plane immediately (state=camera-yield)
Nothing is written to the card or to stdout/stderr (/dev/null); status lives in <warm-dir>/status.
Python 2.6 (head unit) and 3 (host tests).
"""
import errno
import os
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
_PLAT = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
for _p in (HERE, os.path.join(HERE, 'lib'), os.path.join(_PLAT, 'sdk', 'python', 'g80guide')):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import x15_common as common  # noqa: E402

WARM_DIR = os.environ.get('CP_WARM_DIR') or '/tmp/g80carplay_warm'
STATUS_NAME = 'status'
RELEASE_NAME = 'release'
FIFO_NAME = 'warm.fifo'
PARK_Y = 720                               # bottom half of the 1280x1440 X screen (cp_view.PARK_DY)
WIDTH, HEIGHT = 1280, 720
CAMERA_EVERY = 0.5


def status_path(warm_dir=WARM_DIR):
    return os.path.join(warm_dir, STATUS_NAME)


def release_path(warm_dir=WARM_DIR):
    return os.path.join(warm_dir, RELEASE_NAME)


def read_warm_status(warm_dir=WARM_DIR):
    return common.read_kv(status_path(warm_dir))


def write_warm_status(warm_dir, state, **extra):
    fields = {'state': state, 'pid': os.getpid(), 't': int(cp_clock.wall())}
    for k, v in extra.items():
        if v is not None:
            fields[k] = v
    order = ['state', 'pid', 'decoder_pid', 'rung', 'pics', 'wid', 'reason', 't']
    common.write_atomic(status_path(warm_dir), common.format_kv(fields, order))


def pid_alive(pid):
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        return e.errno == errno.EPERM


def pid_cmdline(pid):
    """The process's command line as bytes (b'' if unknown). /proc on the unit; ps on a host without /proc."""
    if pid <= 1:
        return b''
    try:
        return open('/proc/%d/cmdline' % pid, 'rb').read()
    except (IOError, OSError):
        pass
    if os.path.isdir('/proc/self'):
        return b''                         # /proc exists, the pid does not
    try:
        p = subprocess.Popen(['ps', '-p', str(pid), '-o', 'command='], stdout=subprocess.PIPE,
                             stderr=open(os.devnull, 'w'))
        return p.communicate()[0] or b''
    except (IOError, OSError):
        return b''


def is_gst_pid(pid):
    return b'gst-launch' in pid_cmdline(pid)


def is_warm_pid(pid):
    """True only for a live cp_warm.py process: the status file is meego-writable and may be stale (a pid
    reused after a crash), and the engine that signals it runs as root."""
    return b'cp_warm' in pid_cmdline(pid)


def kill_orphan_decoder(warm_dir=WARM_DIR):
    """SIGKILL the status file's decoder if it is still a gst-launch process (its warmer died without
    stopping it: a MIX sink whose window is gone must not keep the video plane). True if one was killed."""
    try:
        dpid = int(read_warm_status(warm_dir).get('decoder_pid', '0') or 0)
    except ValueError:
        return False
    if dpid > 1 and pid_alive(dpid) and is_gst_pid(dpid):
        try:
            os.kill(dpid, signal.SIGKILL)
            return True
        except OSError:
            pass
    return False


def release_boot_warm(warm_dir=WARM_DIR, wait_s=1.5, now_fn=time.time, sleep_fn=time.sleep):
    """Called by cp_engine.py before starting a session. Tells any running boot prewarmer to release
    its decoder and waits up to wait_s for it to exit. Returns one of:
      'warm'     the chip was warm and the warmer was released (session may skip prewarm)
      'released' a non-warm (warming/starting) warmer was released (session should run prewarm)
      'none'     no active warmer was present
    """
    st = read_warm_status(warm_dir)
    state = st.get('state', '')
    if not state or state in ('stopped', 'failed', 'camera-yield', 'released'):
        return 'none'
    was_warm = (state == 'warm')
    try:
        wpid = int(st.get('pid', '0') or 0)
    except ValueError:
        wpid = 0
    try:
        dpid = int(st.get('decoder_pid', '0') or 0)
    except ValueError:
        dpid = 0
    # never trust the pids blindly: a stale status (warmer crashed, pid reused) must not make root
    # signal some other process
    if not (wpid > 1 and pid_alive(wpid) and is_warm_pid(wpid)):
        wpid = 0
    if not (dpid > 1 and pid_alive(dpid) and is_gst_pid(dpid)):
        dpid = 0
    if not wpid and not dpid:
        return 'none'
    if not os.path.isdir(warm_dir):
        return 'none'
    try:
        f = open(release_path(warm_dir), 'w')
        f.write('engine\n')
        f.close()
    except (IOError, OSError):
        pass
    if wpid:
        try:
            os.kill(wpid, signal.SIGTERM)
        except OSError:
            pass
    deadline = now_fn() + wait_s
    while now_fn() < deadline:
        if not (wpid and pid_alive(wpid)) and not (dpid and pid_alive(dpid)):
            break
        sleep_fn(0.05)
    if dpid > 1 and pid_alive(dpid) and is_gst_pid(dpid):
        try:
            os.kill(dpid, signal.SIGKILL)
        except OSError:
            pass
    return 'warm' if was_warm else 'released'


def warm_action(camera, released, stopped):
    """Pure decision helper for the tick loop."""
    if stopped:
        return 'stop'
    if released:
        return 'release'
    if camera is not False:
        return 'camera-yield'
    return 'keep'


def orphaned(getppid=os.getppid):
    """The service is gone without its goodbye: a launcher that crashes takes it along with SIGKILL, but not us. The next service
    starts a warmer of its own, so this one would stay until the power goes, with a decoder and a window (emulator, 2026-12-28)."""
    return getppid() == 1


def _kill_proc(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            end = time.time() + 0.8
            while proc.poll() is None and time.time() < end:
                time.sleep(0.05)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    except Exception:
        pass


def run_warm(warm_dir, clip_path, pre_secs=4.0, pre_pics=5):
    import cp_view as CV
    import x15_view as V
    import gtk
    import gobject

    if not os.path.isdir(warm_dir):
        os.makedirs(warm_dir)
    try:
        os.chmod(warm_dir, 0o755)
    except OSError:
        pass
    fifo = os.path.join(warm_dir, FIFO_NAME)
    if os.path.exists(fifo):
        try:
            os.remove(fifo)
        except OSError:
            pass
    os.mkfifo(fifo)
    rungs = V.decoder_rungs('auto', os.path.exists(V.EMU_MARKER))
    st = {'phase': 'starting', 'quit': False, 'reason': '', 'dec': None, 'fifo_fd': None,
          'pw': None, 'pw_t': 0.0, 'pw_stop': False, 'counter': None, 'pics': 0,
          'cam_t': 0.0, 'x': None, 'win': None, 'area': None, 'wid': 0,
          'rung_i': 0}

    def cur_rung():
        return rungs[st['rung_i']] if st['rung_i'] < len(rungs) else 'mix'

    def on_sig(signum, frame):
        st['quit'] = True
        if not st['reason']:
            st['reason'] = 'sig%d' % signum

    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    def xwin():
        if st['x'] is None:
            import xraise
            st['x'] = xraise.X()
        return st['x']

    def camera_shown():
        try:
            return CV.camera_viewable(xwin())
        except Exception:
            return None

    def keep_sink_parked():
        """Emulator only (xv/x rungs open their own toplevel): keep it in the bottom half (y = 720)."""
        if cur_rung() == 'mix':
            return
        try:
            import xraise
            xw = xwin()
            for w_ in xw.children():
                nm = xw.name(w_) or ''
                if 'gst-launch' not in nm:
                    continue
                a = xw.attrs(w_)
                if a is not None and a.map_state == xraise.IS_VIEWABLE and (a.x, a.y) != (0, PARK_Y):
                    xw.x.XMoveWindow(xw.d, xraise.Window(w_), 0, PARK_Y)
            xw.flush()
        except Exception:
            pass

    def open_fifo():
        if st['fifo_fd'] is None:
            st['fifo_fd'] = os.open(fifo, os.O_RDWR)
        return st['fifo_fd']

    def close_fifo():
        fd = st['fifo_fd']
        st['fifo_fd'] = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def spawn_decoder(counting):
        fd = open_fifo()
        cmd = V.gst_cmd(cur_rung(), st['wid'], WIDTH, HEIGHT)
        if counting:
            ccmd = CV.counting_cmd(cmd)
            if ccmd is not None:
                try:
                    import pty
                    master, slave = pty.openpty()
                except Exception:
                    master, slave = os.pipe()
                try:
                    devnull = open(os.devnull, 'w')
                    p = subprocess.Popen(ccmd, stdin=fd, stdout=slave, stderr=devnull, close_fds=True)
                    devnull.close()
                except Exception:
                    os.close(master)
                    os.close(slave)
                    raise
                os.close(slave)
                c = CV.PicCounter(master)
                c.start()
                st['counter'] = c
                return p
        devnull = open(os.devnull, 'w')
        p = subprocess.Popen(cmd, stdin=fd, stdout=devnull, stderr=devnull, close_fds=True)
        devnull.close()
        return p

    def drop_window():
        win = st['win']
        st['win'] = st['area'] = None
        if win is not None:
            try:
                win.hide()
                win.destroy()
                gtk.gdk.flush()
            except Exception:
                pass

    def shutdown(final_state, reason=''):
        _kill_proc(st['dec'])
        st['dec'] = None
        close_fifo()
        drop_window()
        try:
            if os.path.exists(fifo):
                os.remove(fifo)
        except OSError:
            pass
        write_warm_status(warm_dir, final_state, rung=cur_rung(), pics=st['pics'], wid=st['wid'], reason=reason)
        gtk.main_quit()

    def begin_prewarm(force=False):
        if st['phase'] != 'starting' and not force:
            return
        if not os.path.exists(clip_path):
            shutdown('failed', 'missing-clip')
            return
        if st['area'] is not None and st['area'].window is not None:
            st['wid'] = st['area'].window.xid
        ox, oy = (0, 0)
        if st['win'] is not None and st['win'].window is not None:
            st['win'].window.move(0, PARK_Y)
            st['win'].window.lower()
            gtk.gdk.flush()
            ox, oy = st['win'].window.get_origin()
        # Safety invariant: never start the decoder on the visible front half (y < 720) or with WID=0.
        if oy < PARK_Y:
            shutdown('failed', 'window-not-parked-%d' % oy)
            return
        if cur_rung() == 'mix' and not st['wid']:
            shutdown('failed', 'no-wid')
            return
        try:
            st['pw_stop'] = False
            st['counter'] = None
            st['pics'] = 0
            st['dec'] = spawn_decoder(counting=(pre_pics > 0))
            wfd = os.open(fifo, os.O_WRONLY)
            st['pw_t'] = time.time()
            st['pw'] = V.Prewarm(wfd, clip_path, pre_secs, lambda m: None,
                                 clock=lambda: time.time() + (1e6 if st['pw_stop'] else 0))
            st['pw'].start()
            st['phase'] = 'warming'
            write_warm_status(warm_dir, 'warming', decoder_pid=st['dec'].pid, rung=cur_rung(), wid=st['wid'])
        except Exception as e:
            shutdown('failed', str(e)[:60])

    # Fail safe before even building a window: never start while reverse camera is shown (or X fails).
    cam = camera_shown()
    if cam is not False:
        write_warm_status(warm_dir, 'camera-yield', rung=cur_rung(),
                          reason='camera-at-start' if cam else 'camera-check-at-start')
        return 0

    black = gtk.gdk.Color(0, 0, 0)
    win = gtk.Window(gtk.WINDOW_POPUP)
    win.set_default_size(WIDTH, HEIGHT)
    win.move(0, PARK_Y)
    win.modify_bg(gtk.STATE_NORMAL, black)
    area = gtk.DrawingArea()
    area.set_size_request(WIDTH, HEIGHT)
    area.modify_bg(gtk.STATE_NORMAL, black)
    win.add(area)
    win.realize()
    area.realize()
    # Reparent straight into the bottom (rear-display) half of the 1280x1440 root window: never at y = 0.
    win.window.reparent(gtk.gdk.get_default_root_window(), 0, PARK_Y)
    st['win'], st['area'] = win, area
    st['wid'] = area.window.xid if area.window else 0
    win.connect('map-event', lambda w, e: begin_prewarm() or False)
    win.show_all()
    win.window.move(0, PARK_Y)
    win.window.lower()
    gtk.gdk.flush()
    if area.window is not None:
        st['wid'] = area.window.xid
    write_warm_status(warm_dir, 'starting', rung=cur_rung(), wid=st['wid'])
    start_t = time.time()
    st['cam_t'] = start_t

    def tick():
        now = time.time()
        if orphaned():
            st['quit'], st['reason'] = True, 'service-gone'
        released = os.path.exists(release_path(warm_dir))
        cam_val = False
        if now - st['cam_t'] >= CAMERA_EVERY:
            st['cam_t'] = now
            cam_val = camera_shown()
        act = warm_action(cam_val, released, st['quit'])
        if act == 'stop':
            if released:
                shutdown('released', 'requested')
            else:
                shutdown('stopped', st['reason'])
            return False
        if act == 'release':
            shutdown('released', 'requested')
            return False
        if act == 'camera-yield':
            shutdown('camera-yield', 'camera-up' if cam_val else 'camera-check-failed')
            return False
        keep_sink_parked()
        if st['phase'] == 'starting' and now - start_t > 1.5:
            begin_prewarm()
            return True
        if st['phase'] == 'warming':
            if st['dec'] is not None and st['dec'].poll() is not None and \
                    now - st['pw_t'] < V.FAST_FAIL_S and st['rung_i'] + 1 < len(rungs):
                st['pw_stop'] = True
                _kill_proc(st['dec'])
                st['dec'] = None
                V.drain_fd(st['fifo_fd'])
                st['rung_i'] += 1
                begin_prewarm(force=True)
                return True
            pc = st['counter']
            if pc is not None:
                st['pics'] = pc.pics
            pw = st['pw']
            if pw is not None and pw.state == 'running' and pc is not None and not st['pw_stop'] \
                    and pc.pics >= pre_pics > 0:
                st['pw_stop'] = True
            if pw is None or pw.state == 'done':
                if st['dec'] is None or st['dec'].poll() is not None:
                    shutdown('failed', 'decoder-exited')
                    return False
                if pc is not None:
                    # Replace the counting decoder with a silent idle one so nothing writes to stdout.
                    _kill_proc(st['dec'])
                    V.drain_fd(st['fifo_fd'])
                    st['counter'] = None
                    try:
                        st['dec'] = spawn_decoder(counting=False)
                    except Exception as e:
                        shutdown('failed', str(e)[:60])
                        return False
                st['phase'] = 'warm'
                write_warm_status(warm_dir, 'warm', decoder_pid=st['dec'].pid, rung=cur_rung(),
                                  pics=st['pics'], wid=st['wid'])
        elif st['phase'] == 'warm':
            if st['dec'] is None or st['dec'].poll() is not None:
                shutdown('failed', 'decoder-exited')
                return False
        return True

    gobject.timeout_add(100, tick)
    gtk.main()
    return 0


def main(argv):
    if len(argv) < 3:
        sys.stderr.write(__doc__)
        return 2
    warm_dir = argv[1]
    clip_path = argv[2]
    pre_secs = float(argv[3]) if len(argv) >= 4 else 4.0
    pre_pics = int(argv[4]) if len(argv) >= 5 else 5
    return run_warm(warm_dir, clip_path, pre_secs, pre_pics)


if __name__ == '__main__':
    sys.exit(main(sys.argv))
