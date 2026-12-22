# -*- coding: utf-8 -*-
"""One clock that never jumps, for every CarPlay process on the head unit.

The unit sets its wall clock from MICOM while we run: on 2026-12-09 it went from the default date
(December 31, 19:01) to the right one 64 s after the boot, 16 years in one step (lab docs/57). A
deadline kept in time.time() is then over at once; when the clock goes back (the owner sets it), the
same wait hangs for as long as the step. Python 2.6's own threading and Queue timeouts use time.time()
as well, so the fix is not only in our code:

    import cp_clock     first, before any other module of ours (a default like clock=time.time is bound
                        when its module is loaded)

makes time.time() in this process count the kernel's monotonic clock from BASE. BASE is the same in all
processes and in cpstream.c (now_s), so times that cross a process agree, and it is large, so 0 still
means "long ago" right after the boot. time.strftime() and time.localtime() without a time stay the real
date; wall() is the real time.time(), to_wall(t) turns one of our times into a date.
"""
import sys
import time

BASE = 1000000000.0
wall = getattr(time, '_g80_wall', time.time)
_CLOCK_MONOTONIC = 1


def _make():
    if hasattr(time, 'clock_gettime'):                          # Python 3 (host tests)
        fn, cid = time.clock_gettime, time.CLOCK_MONOTONIC
        return lambda: BASE + fn(cid)
    try:                                                        # Python 2.6, glibc 2.15: in librt
        import ctypes

        class Timespec(ctypes.Structure):
            _fields_ = [('sec', ctypes.c_long), ('nsec', ctypes.c_long)]
        get = ctypes.PyDLL('librt.so.1').clock_gettime          # PyDLL: a call this short keeps the GIL
        get.argtypes, get.restype = [ctypes.c_int, ctypes.POINTER(Timespec)], ctypes.c_int
        byref = ctypes.byref

        def mono():
            ts = Timespec()                                     # one per call: threads
            get(_CLOCK_MONOTONIC, byref(ts))
            return BASE + ts.sec + ts.nsec / 1e9
        if get(_CLOCK_MONOTONIC, byref(Timespec())) == 0 and mono() > BASE:
            return mono
    except Exception:
        pass

    def uptime():                                               # 10 ms steps, still steady
        f = open('/proc/uptime')
        try:
            return BASE + float(f.read().split()[0])
        finally:
            f.close()
    try:
        uptime()
        return uptime
    except Exception:
        return wall


now = _make()


def to_wall(t):
    return t - now() + wall()


def install():
    time._g80_wall = wall
    time.time = now
    for name in ('threading', 'Queue'):                         # 2.6: "from time import time as _time"
        m = sys.modules.get(name)
        if m is not None and getattr(m, '_time', None) is wall:
            m._time = now


install()
