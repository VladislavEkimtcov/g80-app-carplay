# -*- coding: utf-8 -*-
"""Keep the video sink's window on top (head unit, Python 2.6, ctypes + libX11).

    xraise.py list                    every top-level window: id, mapped, geometry, name
    xraise.py watch <log> <stopfile>  remember the windows that exist now; every 200 ms raise any
                                      NEW mapped top-level window (the gst sink's), log each new
                                      window once (id, geometry, name), stop when <stopfile> exists

The head unit has no window manager and the factory HMI repaints over other windows
(games/gtkgamecontrols.md section 7: the games raise themselves every 250 ms). A gst-launch sink
cannot be told to do that, so this does it from outside. If the sink draws on a hardware overlay
plane instead of an X window, raising changes nothing, which is itself a result worth logging.
"""
import ctypes
import ctypes.util
import os
import sys
import time

Window = ctypes.c_ulong


class XWindowAttributes(ctypes.Structure):
    _fields_ = [('x', ctypes.c_int), ('y', ctypes.c_int), ('width', ctypes.c_int),
                ('height', ctypes.c_int), ('border_width', ctypes.c_int), ('depth', ctypes.c_int),
                ('visual', ctypes.c_void_p), ('root', Window), ('class_', ctypes.c_int),
                ('bit_gravity', ctypes.c_int), ('win_gravity', ctypes.c_int),
                ('backing_store', ctypes.c_int), ('backing_planes', ctypes.c_ulong),
                ('backing_pixel', ctypes.c_ulong), ('save_under', ctypes.c_int),
                ('colormap', ctypes.c_ulong), ('map_installed', ctypes.c_int),
                ('map_state', ctypes.c_int), ('all_event_masks', ctypes.c_long),
                ('your_event_mask', ctypes.c_long), ('do_not_propagate_mask', ctypes.c_long),
                ('override_redirect', ctypes.c_int), ('screen', ctypes.c_void_p)]


IS_VIEWABLE = 2
_ERR = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def _ignore(_d, _e):          # windows vanish between XQueryTree and the next call
    return 0


_handler = _ERR(_ignore)


class X(object):
    def __init__(self):
        self.x = ctypes.CDLL(ctypes.util.find_library('X11') or 'libX11.so.6')
        self.x.XOpenDisplay.restype = ctypes.c_void_p
        self.x.XDefaultRootWindow.restype = Window
        self.x.XSetErrorHandler(_handler)
        self.d = self.x.XOpenDisplay(None)
        if not self.d:
            raise RuntimeError('cannot open display %r' % os.environ.get('DISPLAY'))
        self.d = ctypes.c_void_p(self.d)
        self.root = self.x.XDefaultRootWindow(self.d)

    def children(self):
        r, p = Window(), Window()
        kids = ctypes.POINTER(Window)()
        n = ctypes.c_uint()
        if not self.x.XQueryTree(self.d, Window(self.root), ctypes.byref(r), ctypes.byref(p),
                                 ctypes.byref(kids), ctypes.byref(n)):
            return []
        out = [kids[i] for i in range(n.value)]
        if kids:
            self.x.XFree(kids)
        return out

    def attrs(self, w):
        a = XWindowAttributes()
        if not self.x.XGetWindowAttributes(self.d, Window(w), ctypes.byref(a)):
            return None
        return a

    def name(self, w):
        p = ctypes.c_char_p()
        if self.x.XFetchName(self.d, Window(w), ctypes.byref(p)) and p.value is not None:
            v = p.value
            return v.decode('latin-1') if not isinstance(v, str) else v
        return ''

    def describe(self, w):
        a = self.attrs(w)
        if a is None:
            return '0x%x gone' % w
        return '0x%x map=%d %dx%d+%d+%d depth=%d override=%d name=%r' % (
            w, a.map_state, a.width, a.height, a.x, a.y, a.depth, a.override_redirect, self.name(w))

    def raise_(self, w):
        self.x.XRaiseWindow(self.d, Window(w))

    def flush(self):
        self.x.XFlush(self.d)


def main(argv):
    x = X()
    if argv[:1] == ['list']:
        for w in x.children():
            print(x.describe(w))
        return 0
    if argv[:1] == ['watch'] and len(argv) == 3:
        log = open(argv[1], 'a')
        stop = argv[2]
        base = set(x.children())
        log.write('%.3f watch start: %d existing top-level windows\n' % (time.time(), len(base)))
        seen = set()
        raises = 0
        while not os.path.exists(stop):
            for w in x.children():
                if w in base:
                    continue
                a = x.attrs(w)
                if a is None:
                    continue
                if w not in seen:
                    seen.add(w)
                    log.write('%.3f new window %s\n' % (time.time(), x.describe(w)))
                    log.flush()
                if a.map_state == IS_VIEWABLE:
                    x.raise_(w)
                    raises += 1
            x.flush()
            time.sleep(0.2)
        log.write('%.3f watch end: %d new windows, %d raises\n' % (time.time(), len(seen), raises))
        log.close()
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
