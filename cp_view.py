# -*- coding: utf-8 -*-
"""CarPlay hosted viewer: the picture inside the Apps launcher's app window (spec 80 section 4.3).

    cp_view.py <out-dir>          (started by cp_engine.py, one per session)

The excursion 15 card's viewer (tools/excursion15/x15_view.py) made its own 1280x720 popup over the car's
screen, grabbed the pointer and kept raising itself. Hosted, none of that is needed or allowed: the
launcher gives the app a child window (CP_WID, CP_W x CP_H = 1280x627 below the launcher's header), UISM
gives it the front and the touches. This viewer builds one GTK window, reparents it into CP_WID at 0,0,
and the MIX decoder draws into that window (its X id is the sink's WID). The launcher's header with its
BACK button stays above the picture, so there is always an exit that works without instructions.

Reused unchanged from x15_view.py (host-tested there): DecoderManager, PointerRouter, Prewarm,
DecoderStall, gst_cmd, decoder_rungs, drain_fd. Touch goes to the receiver as D/M/U lines on UDP
X15_TOUCH_PORT, mapped from CP_W x CP_H to the phone's picture (x15_common.Layout, no strip).

The phone is asked for a picture of the window's shape (X15_PHONE_H: 1280x624 for 1280x627, cp_proto
PHONE_H), so the sink's stretch to the window is 3 px, not the squash of 720 into 627. The pre-warm clip
is the phone's own 1280x720 capture: after it the decoder is restarted once (FIFO drained, before the role
switch), so the real stream starts in a fresh decoder at its own size (PREWARM_CLIP_H, prewarm_restart).

The pre-warm ends on the decoder's first X15_PREWARM_PICS decoded pictures (docs/38 section 2.2; the
X15_PREWARM_SECS timer stays the ceiling): only the pre-warm decoder runs with its counting element
(identity name=cnt) not silent, its stdout on a pty (line-buffered) read by PicCounter; after the
pre-warm it is always replaced by a fresh, silent decoder (prewarm_restart counted=True).

Commands on stdin (from the engine, in memory - no tmpfs file on this path, docs/34 section 4.3):
  suspend   decoder stopped, then the window destroyed (an unmapped window keeps the overlay alive)
            X15_PARK=1: instead the window goes to the rear-display half (y + 720) with the decoder kept
            (park_choice: not with the reverse camera up; docs/47 section 5)
  resume    a new window, reparented; its map starts the decoder (FIFO drained, key frame asked)
  quit      decoder stopped, window gone, exit
CP_START=suspended starts without a window (CarPlay is out of sight when the session starts). It also
ends on <X15_TMP>/exit_request (the session ends), on stdin EOF (the engine is gone) and when the status
says ended (+3 s). Writes <X15_TMP>/view_status (prewarm=done is what the engine waits for).

No pink screen (car photo 2026-12-05): a starting MixVideoSink fills this window with the EMGD overlay
colour key 0x990099 (magenta, docs/13, docs/30 section 3.1), and until a picture is on the video plane that
key is what the screen shows. Every decoder start (pre-warm, the restart after it, resume, stall restart)
does that. So while there is no picture yet (cover_text) the viewer paints its message over the key again
every COVER_EVERY s, "Decoder chip warming up" while the pre-warm runs. The picture counts as there
PIC_GRACE s after the first phone frame (state video) and after a decoder start during video; then the
window is redrawn the way it always was during video (sink-owned), which brings the picture back.
"""
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_PLAT = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
for _p in (HERE, os.path.join(HERE, 'lib'), os.path.join(_PLAT, 'sdk', 'python', 'g80guide')):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.append(_p)
import x15_common as common  # noqa: E402
import x15_view as V  # noqa: E402

STAGE_RGB = {'ok': (0.45, 0.88, 0.50), 'warn': (0.98, 0.78, 0.30), 'bad': (1.0, 0.42, 0.42)}
TEXT_MAX = 55
WARMING_TEXT = 'Decoder chip warming up'
STARTING_TEXT = 'Starting the picture'
PIC_GRACE = 1.5                            # s: phone frames reach the decoder before the picture counts as up
COVER_EVERY = 0.4                          # s: repaint of the message over the sink's colour key


PARK_DY = 720                              # the rear display's half of the 1280x1440 X screen (no panel in a US car)
CAMERA_WINDOW = 'AppCamera'                # its top-level window is viewable while R is engaged (Excursion 17)
CAMERA_EVERY = 0.5                         # s between camera checks while parked (and after reverse)
REFRESH_OUT = 0.3                          # s the window stays out of CP_WID during an after-reverse refresh

PREWARM_CLIP_H = 720                       # data/prewarm.h264 (make_prewarm.py checks 1280x720)


def hosted_layout(w, h, map_mode, phone_h=common.PHONE_H):
    """The whole app window is picture: no strip (the launcher's header is the exit)."""
    return common.Layout(screen_w=w, screen_h=h, strip_h=0, phone_h=phone_h, map_mode=map_mode)


def prewarm_restart(pw_state, phone_h, restarted, counted=False):
    """True once: the pre-warm clip is done and was a different size from what the phone will send, or
    its decoder counted pictures (a non-silent counter must not stay for the whole drive)."""
    return pw_state == 'done' and (phone_h != PREWARM_CLIP_H or counted) and not restarted


def counting_cmd(cmd):
    """The decoder command with its picture counter (identity name=cnt) reporting each buffer."""
    out = list(cmd)
    for i in range(len(out) - 1):
        if out[i] == 'name=cnt' and out[i + 1] == 'silent=true':
            out[i + 1] = 'silent=false'
            return out
    return None


def is_picture_line(line):
    """gst-launch -v's line for one buffer through the counter (identity last-message, gst 0.10):
    /GstPipeline:pipeline0/GstIdentity:cnt: last-message = "chain   ******* (cnt:sink) (...)"""
    return 'cnt' in line and 'last-message' in line and 'chain' in line


class PicCounter(threading.Thread):
    """Counts the decoded pictures a decoder reports on fd (a pty master or a pipe) until EOF / EIO.
    keep: the first lines go to keep(line) (the gst_*.txt log), so the format can be checked."""

    def __init__(self, fd, keep=None, keep_n=40):
        threading.Thread.__init__(self)
        self.daemon = True
        self.fd, self.keep, self.keep_n = fd, keep, keep_n
        self.pics = 0
        self.first_t = None

    def feed(self, text, now):
        lines = text.split('\n')
        for line in lines:
            if self.keep is not None and self.keep_n > 0 and line.strip():
                self.keep_n -= 1
                self.keep(line.rstrip('\r'))
            if is_picture_line(line):
                self.pics += 1
                if self.first_t is None:
                    self.first_t = now

    def run(self):
        rest = ''
        while True:
            try:
                b = os.read(self.fd, 4096)
            except OSError:
                b = b''                            # EIO: the pty's other end closed (decoder gone)
            if not b:
                break
            text = rest + b.decode('ascii', 'replace')
            cut = text.rfind('\n')
            if cut < 0:
                rest = text[-4096:]
                continue
            rest = text[cut + 1:]
            self.feed(text[:cut], time.time())
        try:
            os.close(self.fd)
        except OSError:
            pass


def stage_text(st):
    """Big centre text while there is no picture (x15_common.describe_status, the card's wording)."""
    d = common.describe_status(st)
    text = d['text']
    if len(text) > TEXT_MAX:
        text = text[:TEXT_MAX - 3] + '...'
    return d['level'], text


def cover_text(status, warming, video_since, now, grace=PIC_GRACE):
    """(level, text) to paint over the sink's colour key while there is no picture yet; None once the
    picture shows. warming: the pre-warm clip is still decoding. video_since: the later of the first phone
    frame (state video) and the current decoder's start, or None before any phone frame."""
    if (status or {}).get('state') == 'video':
        if video_since is not None and now - video_since >= grace:
            return None
        return ('ok', STARTING_TEXT)
    if warming:
        return ('warn', WARMING_TEXT)
    return stage_text(status)


def camera_viewable(windows, viewable=2):
    """windows: [(name, map_state or None)] of the root's children. True: the reverse camera shows."""
    for name, state in windows:
        if name == CAMERA_WINDOW and state == viewable:
            return True
    return False


def park_choice(enabled, dec_state, has_window, video_seen, camera):
    """What a 'suspend' does (docs/47 section 5): 'park' = the window moves to the rear-display half and the
    decoder keeps every frame (the return needs no key frame); 'stop' = decoder stopped, window destroyed.
    camera: True / False / None (unknown: X error). Parks only with a running decoder fed by the phone."""
    if not enabled or dec_state != 'running' or not has_window or not video_seen:
        return 'stop'
    return 'park' if camera is False else 'stop'


def camera_refresh_due(cam_pending, ui_active, has_window, dec_state, camera):
    """After reverse (docs/47 section 10, car 2026-12-20): the camera ended a suspend, fg resumed the picture
    1 s later, the viewer said 'picture up', yet the screen showed CarPlay's own page until HOME + Apps moved
    the window out of CP_WID and back (park/unpark, same decoder). So once the camera has been seen, the viewer
    does that move itself as soon as it is in front with a running decoder and the camera window is surely
    gone. True: refresh now. camera: True / False / None (X error: wait)."""
    return bool(cam_pending) and ui_active and has_window and dec_state == 'running' and camera is False


def read_note(path):
    """(main, hint) from the engine's <tmp>/note (two lines), None when there is none."""
    try:
        lines = open(path).read().splitlines()
    except Exception:
        return None
    if not lines or not lines[0].strip():
        return None
    return (lines[0].strip()[:TEXT_MAX], (lines[1].strip() if len(lines) > 1 else '')[:70])


def run_view(outdir):
    import gtk
    import gobject

    tmp = common.env_str('TMP', '/tmp/g80carplay/t')
    fifo = common.env_str('FIFO', os.path.join(tmp, 'video.fifo'))
    status_path = common.env_str('STATUS', os.path.join(tmp, 'status'))
    port = common.env_int('TOUCH_PORT', 47024)
    rungs = V.decoder_rungs(common.env_str('DECODER', 'mix'), os.path.exists(V.EMU_MARKER))
    try:
        wid = int(os.environ.get('CP_WID', '0'))
    except ValueError:
        wid = 0
    W = max(320, min(1280, int(os.environ.get('CP_W', '1280') or 1280)))
    H = max(240, min(720, int(os.environ.get('CP_H', '627') or 627)))
    phone_h = common.env_int('PHONE_H', common.PHONE_H, 480, 720)
    layout = hosted_layout(W, H, common.env_str('VIDEO_MAP', 'scale'), phone_h)
    clip = common.env_str('PREWARM_CLIP', '')
    pre_secs = common.env_float('PREWARM_SECS', 4.0, 1, 10)
    pre_pics = common.env_int('PREWARM_PICS', 0, 0, 300)
    park_on = common.env_int('PARK', 0, 0, 1) == 1
    park_max = common.env_float('PARK_MAX', 600.0, 30, 3600)
    pic_resume = common.env_int('PIC_COUNT', 0, 0, 1) == 1     # test runs: time a resume's first picture
    logf = open(os.path.join(outdir, 'view.txt'), 'a')
    t0 = time.time()
    st = {'status': {}, 'video_t': None, 'quit': False, 'ended_t': None, 'prewarm': None,
          'ui': common.UI_SUSPENDED if os.environ.get('CP_START') == 'suspended' else common.UI_ACTIVE,
          'resumed': False, 'built_t': 0.0, 'sinks': {}, 'ticks': 0, 'pw_restarted': False,
          'pw_count': False, 'pw_counter': None, 'pw_stop': False, 'pw_t': None,
          'cover': ('warn', 'starting'), 'cover_t': 0.0,
          'parked_t': None, 'park_from': (0, 0), 'cam_t': 0.0, 'parks': 0, 'xnames': {},
          'cam_pending': False, 'refresh_t': None, 'refreshes': 0, 'cam_front': False,
          'rs_count': False, 'rs_counter': None, 'rs_t': None, 'rs_touch': 0, 'rs_warned': False}
    ui = {'win': None, 'area': None}

    def log(msg):
        if common.log_open() or 'RESULT' in msg or st['quit']:
            logf.write('[%7.2f] %s\n' % (time.time() - t0, msg))
            logf.flush()

    def ev(msg):
        """The viewer's timeline, always (a few lines per session): the engine copies it into carplay.log
        (docs/47 section 3: the slow return after BACK)."""
        log(msg)
        try:
            f = open(os.path.join(tmp, 'view_events'), 'a')
            f.write('%s %s\n' % (time.strftime('%H:%M:%S'), msg))
            f.close()
        except Exception:
            pass

    usock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(line):
        try:
            usock.sendto(line.encode('ascii'), ('127.0.0.1', port))
        except Exception as e:
            log('touch send: %r' % (e,))

    router = V.PointerRouter(layout, send, lambda why: None)    # no EXIT button hosted: BACK is the exit
    stall = V.DecoderStall()

    def open_fifo():
        return os.open(fifo, os.O_RDWR)            # never EOF, never blocks on open

    def spawn(rung, n, fd):
        cmd = V.gst_cmd(rung, ui['area'].window.xid, W, H)
        out = open(os.devnull, 'w')
        if common.log_open():
            out = open(os.path.join(outdir, 'gst_%d_%s.txt' % (n, rung)), 'w')
            out.write('PIPELINE: %s\n' % ' '.join(cmd))
            out.flush()
        which = 'pw' if st['pw_count'] else ('rs' if st['rs_count'] else None)
        ccmd = counting_cmd(cmd) if which else None
        st['pw_count'] = st['rs_count'] = False    # the pre-warm decoder counts; with PIC_COUNT a resume's
        if ccmd is not None:
            try:
                return spawn_counting(ccmd, fd, out, which)
            except Exception as e:
                log('picture counter not started (%r)' % (e,))
        return subprocess.Popen(cmd, stdin=fd, stdout=out, stderr=out, close_fds=True)

    def spawn_counting(cmd, fd, out, which='pw'):
        """stdout on a pty: gst-launch's per-buffer lines arrive at once, not in 4 KB lumps."""
        try:
            import pty
            master, slave = pty.openpty()
        except Exception:
            master, slave = os.pipe()
        try:
            p = subprocess.Popen(cmd, stdin=fd, stdout=slave, stderr=out, close_fds=True)
        except Exception:
            os.close(master)
            os.close(slave)
            raise
        os.close(slave)
        keep = None
        if common.log_open():
            def keep(line):
                try:
                    out.write(line + '\n')
                    out.flush()
                except Exception:
                    pass
        c = PicCounter(master, keep)
        c.start()
        st[which + '_counter'] = c
        if which == 'pw':
            log('pre-warm decoder counts its pictures (ends after %d, or %.0f s)' % (pre_pics, pre_secs))
        else:
            log('resumed decoder counts its pictures (PIC_COUNT)')
        return p

    dec = V.DecoderManager(open_fifo, spawn, rungs, send, log, kick=lambda: V.kick_cpstream(tmp, log))
    black = gtk.gdk.Color(0, 0, 0)
    mask = gtk.gdk.BUTTON_PRESS_MASK | gtk.gdk.BUTTON_RELEASE_MASK | gtk.gdk.POINTER_MOTION_MASK

    def center_text(cr, text, y, size, rgb, bold=True):
        cr.select_font_face('Sans', 0, 1 if bold else 0)
        cr.set_font_size(size)
        ext = cr.text_extents(text)
        cr.set_source_rgb(*rgb)
        cr.move_to(max(10, (W - ext[2]) / 2.0 - ext[0]), y)
        cr.show_text(text)

    def on_expose(widget, event):
        cover = st['cover']
        if cover is None and dec.rung == 'mix':
            return True                            # the sink paints this window
        cr = widget.window.cairo_create()
        cr.set_source_rgb(0.024, 0.063, 0.102)     # the Apps background (#06101a), also over the colour key
        cr.paint()
        if cover is None:
            return True
        level, text = cover
        hint = cover[2] if len(cover) > 2 else 'BACK hides CarPlay. Hold BACK to end it.'
        if len(text) > TEXT_MAX:
            text = text[:TEXT_MAX - 3] + '...'
        center_text(cr, 'Apple CarPlay', H / 2 - 60, 44, (0.92, 0.93, 0.95))
        center_text(cr, text, H / 2 + 20, 34, STAGE_RGB.get(level, STAGE_RGB['warn']))
        center_text(cr, hint, H / 2 + 100, 26, (0.62, 0.70, 0.78), False)
        return True

    def ev_xy(event):
        w = ui['win']
        ox, oy = (0, 0)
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
            return False
        if dec.state == 'idle':
            warm = bool(clip) and not st['resumed'] and st['prewarm'] is None and os.path.exists(clip)
            st['pw_count'] = warm and pre_pics > 0
            ev('window mapped: decoder start%s' % (' with the pre-warm' if warm else ''))
            dec.start()
            st['pw_count'] = False
            if warm:
                try:
                    wfd = os.open(fifo, os.O_WRONLY)
                    st['pw_t'] = time.time()
                    st['prewarm'] = V.Prewarm(wfd, clip, pre_secs, log,
                                              clock=lambda: time.time() + (1e6 if st['pw_stop'] else 0))
                    st['prewarm'].start()
                    log('prewarm: feeding %s for %.0f s' % (clip, pre_secs))
                except OSError as e:
                    log('prewarm: %r' % (e,))
            write_view_status()                    # the engine times the decoder start (decoder_pid)
        return False

    def build_window():
        """A fresh window inside the launcher's app window (at the start and on every resume)."""
        win = gtk.Window(gtk.WINDOW_POPUP)
        win.set_default_size(W, H)
        win.modify_bg(gtk.STATE_NORMAL, black)
        area = gtk.DrawingArea()
        area.set_size_request(W, H)
        area.modify_bg(gtk.STATE_NORMAL, black)
        area.add_events(mask)
        win.add(area)
        area.connect('expose-event', on_expose)
        area.connect('button-press-event', on_press)
        area.connect('motion-notify-event', on_motion)
        area.connect('button-release-event', on_release)
        win.connect('map-event', on_map)
        win.realize()
        parent = None
        if wid:
            try:
                parent = gtk.gdk.window_foreign_new(wid)
            except Exception as e:
                log('foreign window 0x%x: %r' % (wid, e))
        if parent is not None:
            win.window.reparent(parent, 0, 0)
        else:
            win.move(0, 720 - H)                   # standalone (no launcher): below a header-sized gap
        ui['win'], ui['area'] = win, area
        st['built_t'] = time.time()
        win.show_all()
        log('window 0x%x in 0x%x (%dx%d)' % (area.window.xid if area.window else 0, wid, W, H))

    def drop_window():
        win = ui['win']
        ui['win'] = ui['area'] = None
        if win is not None:
            win.hide()
            win.destroy()
        gtk.gdk.flush()

    def keep_sinks():
        """Emulator only (xv/x rungs, no MIX there): those sinks open their own toplevel; put it over our
        window. MIX draws into our window and needs nothing."""
        if dec.rung == 'mix' or ui['win'] is None or ui['win'].window is None:
            return
        try:
            import xraise
        except Exception:
            return
        if 'x' not in st['sinks']:
            st['sinks']['x'] = xraise.X()
        xw = st['sinks']['x']
        ox, oy = ui['win'].window.get_origin()
        for w_ in xw.children():
            if 'gst-launch' not in (xw.name(w_) or ''):
                continue
            a = xw.attrs(w_)
            if a is not None and a.map_state == xraise.IS_VIEWABLE and (a.x, a.y) != (ox, oy):
                xw.x.XMoveWindow(xw.d, xraise.Window(w_), ox, oy)
            xw.raise_(w_)
        xw.flush()

    def write_view_status():
        pw = 'off' if st['prewarm'] is None else st['prewarm'].state
        if pw == 'done' and prewarm_restart(pw, phone_h, st['pw_restarted'], st['pw_counter'] is not None):
            pw = 'running'                         # not done until the decoder is fresh (tick)
        common.write_atomic(os.path.join(tmp, 'view_status'), common.format_kv(
            {'rung': dec.rung or '', 'decoder_pid': dec.pid(), 'prewarm': pw, 'starts': dec.starts,
             'ui': st['ui'], 'state': dec.state, 'stall_restarts': stall.count,
             'pw_pics': st['pw_counter'].pics if st['pw_counter'] is not None else '',
             'parked': '1' if st['parked_t'] is not None else '0', 'parks': st['parks']},
            ['rung', 'decoder_pid', 'prewarm', 'starts', 'ui']))

    def xwin():
        if 'x' not in st['sinks']:
            import xraise
            st['sinks']['x'] = xraise.X()
        return st['sinks']['x']

    def camera_shown():
        """True / False: is AppCamera's window viewable (R engaged); None when X cannot say."""
        try:
            xw = xwin()
            wins = []
            for w_ in xw.children():
                if w_ not in st['xnames']:
                    st['xnames'][w_] = xw.name(w_) or ''
                a = xw.attrs(w_) if st['xnames'][w_] == CAMERA_WINDOW else None
                wins.append((st['xnames'][w_], a.map_state if a is not None else None))
            return camera_viewable(wins)
        except Exception as e:
            log('camera check: %r' % (e,))
            return None

    def park_view(now):
        """BACK/HOME with PARK=1: the window (and with it the sink's picture) goes to the rear half of the
        X screen, the decoder keeps decoding every frame. Touch is let go."""
        w = ui['win'].window
        ox, oy = w.get_origin()
        router.close()
        w.reparent(gtk.gdk.get_default_root_window(), ox, oy + PARK_DY)
        gtk.gdk.flush()
        st['ui'] = common.UI_SUSPENDED
        st['parked_t'], st['park_from'], st['cam_t'] = now, (ox, oy), now
        st['parks'] += 1
        ev('parked: window %d,%d -> %d,%d (rear half), decoder kept (%d)' % (ox, oy, ox, oy + PARK_DY, st['parks']))
        write_view_status()

    def put_back(home):
        """The window back into CP_WID at 0,0 (on top of the app's own page), or to home standalone."""
        parent = None
        if wid:
            try:
                parent = gtk.gdk.window_foreign_new(wid)
            except Exception as e:
                log('foreign window 0x%x: %r' % (wid, e))
        if parent is not None:
            ui['win'].window.reparent(parent, 0, 0)
        else:
            ui['win'].window.move(*home)
        gtk.gdk.flush()

    def refresh_out(now):
        """After reverse: the window leaves CP_WID for the rear half (the park move, decoder kept) ..."""
        w = ui['win'].window
        ox, oy = w.get_origin()
        w.reparent(gtk.gdk.get_default_root_window(), ox, oy + PARK_DY)
        gtk.gdk.flush()
        st['refresh_t'], st['park_from'] = now, (ox, oy)
        st['refreshes'] += 1
        ev('camera gone: picture window refresh %d (out of the app window, decoder kept)' % st['refreshes'])

    def refresh_back(now):
        """... and REFRESH_OUT s later comes back, as Apps did after HOME (unpark)."""
        st['refresh_t'] = None
        if ui['win'] is None or ui['win'].window is None:
            return
        put_back(st['park_from'])
        if ui['area'] is not None:
            ui['area'].queue_draw()
        ev('camera gone: picture window back on top (same decoder)')

    def unpark_view(now):
        put_back(st['park_from'])
        ev('unparked after %.1f s: window back, same decoder (no restart, no key frame needed)' % (
            now - st['parked_t']))
        st['parked_t'] = None
        st['ui'] = common.UI_ACTIVE
        if ui['area'] is not None:
            ui['area'].queue_draw()
        write_view_status()

    def stop_parked(why):
        """Parked, then the camera came up (or too long, or X failed): the normal suspend."""
        t_ = time.time()
        parked = t_ - st['parked_t']
        st['parked_t'] = None
        if why == 'camera window up':
            st['cam_pending'] = True
        rs_end('park ended')
        dec.suspend()
        drop_window()
        ev('park ended (%s) after %.0f s: decoder stopped, window destroyed (%.1f s)' % (
            why, parked, time.time() - t_))
        write_view_status()

    def suspend_view():
        if st['ui'] == common.UI_SUSPENDED or st['quit']:
            return
        if st['refresh_t'] is not None:            # mid-refresh: the window is out already; put it back first
            refresh_back(time.time())
        if park_on:
            has_win = ui['win'] is not None and ui['win'].window is not None
            cam = camera_shown() if has_win and dec.state == 'running' else None
            how = park_choice(park_on, dec.state, has_win, st['video_t'] is not None, cam)
            if how == 'park':
                park_view(time.time())
                return
            ev('not parked (decoder %s, picture %s, camera %s): normal suspend' % (
                dec.state, 'seen' if st['video_t'] else 'none', cam))
            if cam:
                st['cam_pending'] = True           # refresh the window once the camera has gone
        st['ui'] = common.UI_SUSPENDED
        t_ = time.time()
        rs_end('suspended again')
        router.close()
        dec.suspend()
        drop_window()
        ev('suspended: decoder stopped, window destroyed (%.1f s)' % (time.time() - t_))
        write_view_status()

    def rs_end(why):
        """PIC_COUNT: a timed resume that ends before its first picture says so."""
        if st['rs_t'] is not None:
            ev('resume: %s %.1f s after the resume with no decoded picture (touches %d)' % (
                why, time.time() - st['rs_t'], router.n['D'] - st['rs_touch']))
            st['rs_t'] = None

    def rs_check(now):
        """PIC_COUNT: the resumed decoder's first decoded picture, and the touches before it (docs/47 7)."""
        if st['rs_t'] is None:
            return
        rc = st['rs_counter']
        if rc is not None and rc.first_t is not None:
            ev('resume: first decoded picture %.1f s after the resume (%.1f s after the decoder start), '
               'touches before it %d' % (rc.first_t - st['rs_t'], rc.first_t - (dec.started or rc.first_t),
                                         router.n['D'] - st['rs_touch']))
            st['rs_t'] = None
        elif not st['rs_warned'] and now - st['rs_t'] > 20:
            st['rs_warned'] = True
            ev('resume: no decoded picture 20 s after the resume (touches %d)' % (router.n['D'] - st['rs_touch']))

    def resume_view():
        if st['quit']:
            return
        if st['parked_t'] is not None:
            unpark_view(time.time())
            return
        if st['ui'] == common.UI_ACTIVE:
            return
        st['ui'] = common.UI_ACTIVE
        st['resumed'] = True
        ev('resume asked: new window, decoder restarting')
        if pic_resume:
            st['rs_count'], st['rs_counter'], st['rs_t'] = True, None, time.time()
            st['rs_touch'], st['rs_warned'] = router.n['D'], False
        dec.resume()
        build_window()
        write_view_status()

    def close_view(why):
        if st['quit']:
            return
        st['quit'] = True
        router.close()
        dec.stop()
        drop_window()
        log('RESULT view decoders=%s touch=%r video_s=%s stall_restarts=%d exit=%s' % (
            ','.join(dec.results[-20:]) or 'none', router.n,
            '%.1f' % (time.time() - st['video_t']) if st['video_t'] else 'never', stall.count, why))
        write_view_status()
        gtk.main_quit()

    def on_stdin(fd, cond):
        try:
            line = os.read(fd, 256)
        except OSError:
            line = b''
        if not line:
            close_view('engine gone')
            return False
        for cmd in line.decode('ascii', 'replace').split():
            if cmd == 'suspend':
                suspend_view()
            elif cmd == 'resume':
                resume_view()
            elif cmd == 'quit':
                close_view('quit')
                return False
        return True

    def tick():
        st_ = st
        now = time.time()
        router.flush(now)                          # every 50 ms: the last finger move of a drag
        st_['ticks'] += 1
        if st_['ticks'] % 4:
            return True
        if os.path.exists(os.path.join(tmp, 'exit_request')):
            close_view('exit request: %s' % common.exit_reason(tmp))
            return False
        if st_['ui'] == common.UI_SUSPENDED:
            if st_['parked_t'] is None:
                V.drain_fd(dec.fd)                 # nobody decodes: discard what the receiver writes
            else:
                if now - st_['cam_t'] >= CAMERA_EVERY:
                    st_['cam_t'] = now
                    cam = camera_shown()
                    if cam is not False:
                        stop_parked('camera window up' if cam else 'camera check failed')
                if st_['parked_t'] is not None and now - st_['parked_t'] > park_max:
                    stop_parked('parked longer than %.0f s' % park_max)
        elif dec.state == 'idle' and ui['area'] is not None and ui['area'].window is not None \
                and now - st_['built_t'] > 1.5:
            log('no map event 1.5 s after the window was built: starting the decoder')
            ev('no map event 1.5 s after the window was built: decoder start')
            dec.start()
        s = common.read_kv(status_path)
        if s.get('state') != st_['status'].get('state'):
            log('status %s -> %s' % (st_['status'].get('state'), s.get('state')))
            if s.get('state') == 'video' and st_['video_t'] is None:
                st_['video_t'] = now
            if s.get('state') == 'ended':
                st_['ended_t'] = now
            st_['status'] = s
            if ui['area'] is not None:
                ui['area'].queue_draw()
        else:
            st_['status'] = s
        pw_ = st_['prewarm']
        warming = pw_ is not None and (pw_.state == 'running' or prewarm_restart(
            pw_.state, phone_h, st_['pw_restarted'], st_['pw_counter'] is not None))
        since = None
        if st_['video_t'] is not None:             # a resume's window and its decoder start count too
            since = max(st_['video_t'], dec.started or 0.0, st_['built_t'])
        cover = cover_text(s, warming, since, now)
        note = read_note(os.path.join(tmp, 'note'))
        if note is not None:
            cover = ('warn', note[0], note[1])    # the Excursion 19 test run's step (engine), over everything
        if cover != st_['cover']:
            if (cover is None) != (st_['cover'] is None):
                ev('picture %s%s' % ('up: the sink owns the window' if cover is None else 'not up: message over the colour key',
                                     ' (%.1f s after the decoder start)' % (now - dec.started) if dec.started else ''))
            st_['cover'] = cover
            st_['cover_t'] = now
            if ui['area'] is not None:
                ui['area'].queue_draw()
        elif cover is not None and now - st_['cover_t'] >= COVER_EVERY and ui['area'] is not None:
            st_['cover_t'] = now                   # a starting sink fills the window with its colour key
            ui['area'].queue_draw()
        if st_['ui'] == common.UI_ACTIVE and st_['refresh_t'] is not None:
            if now - st_['refresh_t'] >= REFRESH_OUT:
                refresh_back(now)
        elif st_['ui'] == common.UI_ACTIVE and park_on and now - st_['cam_t'] >= CAMERA_EVERY:
            st_['cam_t'] = now                     # in front: watch the reverse camera (docs/47 section 10)
            has_win = ui['win'] is not None and ui['win'].window is not None
            cam = camera_shown() if has_win and dec.state == 'running' else None
            if cam and not st_['cam_front']:
                st_['cam_front'] = True
                st_['cam_pending'] = True
                ev('camera window up while CarPlay is in front (no bg)')
            elif cam is False:
                st_['cam_front'] = False
            if st_['cover'] is None and camera_refresh_due(st_['cam_pending'], True, has_win, dec.state, cam):
                st_['cam_pending'] = False
                refresh_out(now)
        if st_['ui'] == common.UI_ACTIVE:
            keep_sinks()
            if dec.state == 'running' and s.get('state') == 'video' and \
                    stall.check(now, now - dec.started, common._num(s, 'write_busy', 0.0, float)):
                log('decoder stalled (receiver stuck %s s writing); restarting (%d)' % (s.get('write_busy'), stall.count))
                dec.restart()
        pw = st_['prewarm']
        pc = st_['pw_counter']
        if pw is not None and pw.state == 'running' and pc is not None and not st_['pw_stop'] \
                and pc.pics >= pre_pics > 0:
            st_['pw_stop'] = True                  # the clip feeder sees its end at once
            log('prewarm: %d decoded pictures %.1f s after the decoder start (first at %.1f s): ending' % (
                pc.pics, now - st_['pw_t'], (pc.first_t or now) - st_['pw_t']))
        if pw is not None and prewarm_restart(pw.state, phone_h, st_['pw_restarted'], pc is not None):
            st_['pw_restarted'] = True
            if pc is not None:
                log('prewarm: %d pictures decoded in all' % pc.pics)
            if dec.state == 'running':
                log('pre-warm done (1280x%d clip); decoder restarted for the 1280x%d stream' % (
                    PREWARM_CLIP_H, phone_h))
                dec.restart()
            write_view_status()
        rs_check(now)
        dec.watchdog(now)
        if dec.state == 'none' and dec.none_since and now - dec.none_since > 10:
            common.request_exit(tmp, 'no-decoder', 'viewer')
        if st_['ticks'] % 20 == 0:
            write_view_status()
        if st_['ended_t'] and now - st_['ended_t'] > 3:
            close_view('session ended')
            return False
        return True

    if st['ui'] == common.UI_ACTIVE:
        build_window()
    else:
        dec.fd = open_fifo()                       # drained while out of sight
        dec.state = 'suspended'
        dec.starts = 1                             # the first start drains the FIFO and asks for a key frame
    write_view_status()
    gobject.io_add_watch(sys.stdin.fileno(), gobject.IO_IN | gobject.IO_HUP | gobject.IO_ERR, on_stdin)
    gobject.timeout_add(50, tick)
    log('viewer start: fifo %s, touch port %d, rungs %r, %dx%d in 0x%x, %s, prewarm %s, phone 1280x%d' % (
        fifo, port, rungs, W, H, wid, st['ui'], clip or 'off', phone_h))
    gtk.main()
    logf.close()
    return 0


if __name__ == '__main__':
    if len(sys.argv) >= 2:
        sys.exit(run_view(sys.argv[1]))
    sys.stderr.write(__doc__)
    sys.exit(2)
