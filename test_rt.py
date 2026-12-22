"""For the tests that work in real time (sound, packets): is it the program, or did this computer stand still?

steady(fn, fails, timing) runs fn() beside a thread that naps 5 ms again and again. When checks failed AND a nap took
30 ms too long, the computer stalled (GitHub's Mac runners do, for 100 ms and more): fn runs again, three times at
most. If the last run stalled too, the failures named in `timing` are not counted (they judge the computer) and are
printed as skipped; every other failure counts. On a computer that does not stall all of them count, the first time.
"""
import threading
import time

NAP, LATE = 0.005, 0.030


class Stalls(threading.Thread):
    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.n, self.worst, self.quit = 0, 0.0, False

    def run(self):
        while not self.quit:
            t = time.time()
            time.sleep(NAP)
            late = time.time() - t - NAP
            self.worst = max(self.worst, late)
            self.n += late > LATE


def steady(fn, fails, timing=(), tries=3):
    for k in range(tries):
        n0, probe = len(fails), Stalls()
        probe.start()
        try:
            fn()
        finally:
            probe.quit = True
            probe.join()
        if len(fails) == n0 or not probe.n:
            return
        why = 'this computer stood still %d times, up to %d ms' % (probe.n, probe.worst * 1000)
        if k + 1 < tries:
            print('again: %s' % why)
            del fails[n0:]
    for f in [f for f in fails[n0:] if f.startswith(tuple(timing) or ('\0',))]:
        fails.remove(f)
        print('skip %s (%s)' % (f.split(':')[0], why))
