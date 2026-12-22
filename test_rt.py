"""For the tests that work in real time (sound, packets): is it the program, or did this computer stand still?

steady(fn, fails, timing) runs fn() beside a process that naps 20 ms again and again, as the helpers under test do.
When checks failed AND a nap took 20 ms too long, the computer stalled (GitHub's Mac runners do, for 100 ms and
more): fn runs again, three times at most. If the last run stalled too, the failures named in `timing` are not
counted (they judge the computer) and are printed as skipped; every other failure counts. On a computer that does
not stall all of them count, the first time.
"""
import subprocess
import sys

PROBE = r'''
import sys, threading, time
end = []
t = threading.Thread(target=lambda: end.append(sys.stdin.read()))
t.daemon = True
t.start()
n, worst = 0, 0.0
while not end:
    a = time.time()
    time.sleep(0.020)
    late = time.time() - a - 0.020
    worst = max(worst, late)
    n += late > 0.020
print('%d %d' % (n, worst * 1000))
'''


def steady(fn, fails, timing=(), tries=3):
    for k in range(tries):
        n0 = len(fails)
        p = subprocess.Popen([sys.executable, '-c', PROBE], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            fn()
        finally:
            n, worst = [int(x) for x in p.communicate(b'')[0].split()]
        if len(fails) == n0 or not n:
            return
        why = 'this computer stood still %d times, up to %d ms' % (n, worst)
        if k + 1 < tries:
            print('again: %s' % why)
            del fails[n0:]
    for f in [f for f in fails[n0:] if f.startswith(tuple(timing) or ('\0',))]:
        fails.remove(f)
        print('skip %s (%s)' % (f.split(':')[0], why))
