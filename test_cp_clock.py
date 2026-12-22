# -*- coding: utf-8 -*-
"""cp_clock: no CarPlay process may measure time with the wall clock (the unit sets it while we run)."""
import ast
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FAILS = []
N = [0]


def check(ok, what, info=''):
    N[0] += 1
    if not ok:
        FAILS.append(what)
        print('FAIL %s %s' % (what, info))


def child(code):
    p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         cwd=os.path.join(HERE, 'lib'))
    return p.communicate()[0].decode('utf-8', 'replace').strip()


# 1. the wall clock jumps both ways: time.time() goes on, the real one stays reachable
out = child('''
import time
real, off = time.time, [0.0]
time.time = lambda: real() + off[0]
import cp_clock
a = time.time(); w = cp_clock.wall()
off[0] = -5e8; b = time.time()
off[0] = 5e8; c = time.time()
print(a > 1e9 and 0 <= b - a < 1 and 0 <= c - b < 1 and abs(cp_clock.wall() - w - 5e8) < 5,
      abs(cp_clock.to_wall(time.time() - 60) - (cp_clock.wall() - 60)) < 1)
import importlib; importlib.reload(cp_clock)
print(cp_clock.wall() - w > 4e8, time.time() - a < 5)
''')
check(out.split() == ['True'] * 4, 'steady while the wall clock jumps, wall() real, loading twice is harmless', out)

# 2. the clock agrees between two processes
two = 'import cp_clock, time; print(repr(time.time()))'
a, b = float(child(two)), float(child(two))
check(0 <= b - a < 30, 'two processes agree', '%r %r' % (a, b))

# 3. Python 2.6's threading and Queue took time.time when they were loaded: replaced, others left alone
out = child('''
import sys, time, types
for n in ('Queue',):
    sys.modules[n] = types.ModuleType(n); sys.modules[n]._time = time.time
import threading; own = threading._time
import cp_clock
print(sys.modules['Queue']._time is cp_clock.now, threading._time is own)
''')
check(out.split() == ['True', 'True'], "2.6's Queue/threading clock replaced", out)

# 4. every shipped module that asks for the time loads cp_clock, and before any other module of ours
ours = set(f[:-3] for d in (HERE, os.path.join(HERE, 'lib')) for f in os.listdir(d) if f.endswith('.py'))
ours |= set(['x15_common', 'x15_guide'])
build = open(os.path.join(HERE, 'build.sh')).read()
seen = 0
for d in (HERE, os.path.join(HERE, 'lib')):
    for f in sorted(os.listdir(d)):
        src = open(os.path.join(d, f), encoding='utf-8').read() if f.endswith('.py') else ''
        if not re.search(r'[/"]%s\b' % re.escape(f), build) or 'time.time' not in src or f == 'cp_clock.py':
            continue
        first = [n.name for s in ast.walk(ast.parse(src)) if isinstance(s, ast.Import) for n in s.names if n.name in ours]
        if f in ('dcard.py', 'xraise.py', 'x8_offline.py'):   # tools: only their own command line uses the time
            continue
        seen += 1
        top = [n.name for s in ast.parse(src).body if isinstance(s, ast.Import) for n in s.names if n.name in ours]
        check(top[:1] == ['cp_clock'], '%s loads cp_clock first' % f, repr(top or first))
check(seen >= 15, 'modules looked at', '%d' % seen)
check('"$LIB/cp_clock.py"' in build, 'cp_clock.py ships')

print('test_cp_clock: %d checks, %d failed' % (N[0], len(FAILS)))
sys.exit(1 if FAILS else 0)
