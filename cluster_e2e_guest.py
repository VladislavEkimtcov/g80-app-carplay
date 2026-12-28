# -*- coding: utf-8 -*-
"""Emulator only (cluster_emulator_e2e.sh): the Jukebox source on the instrument cluster (spec 80 section 11.8) with the real
UISM, MICOM manager, radio apps and can0. Guest root, Python 2.6; cp_snd.py runs as meego. About 30 s."""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cp_can  # noqa: E402
import cp_music as M  # noqa: E402
import cp_snd as S  # noqa: E402

FAILS = []


def check(ok, what):
    print('  %s %s' % (ok and 'PASS' or 'FAIL', what))
    sys.stdout.flush()
    if not ok:
        FAILS.append(what)


def hexs(b):
    return ''.join(['%02X' % x for x in bytearray(b)])


class World(object):
    def __init__(self):
        self.said, self.heard = [], []
        cmd = M.snd_command(script=os.path.join(HERE, 'cp_snd.py'))
        self.snd = M.LineProc('cp_snd', cmd[0], cmd[1], self.said.append, self.say)
        self.can = cp_can.CanSocket('can0', [M.CLUSTER_ID])
        self.other = cp_can.CanSocket('can0', [M.CLUSTER_ID])    # hears both: what the cluster hears
        self.cluster = M.Cluster(self.snd.put, self.can, self.say)

    def say(self, s):
        print('      %s' % s)

    def run(self, wait, stop=lambda: False, **kw):
        end = time.time() + wait
        while time.time() < end and not stop():
            self.cluster.tick(time.time(), **kw)
            f = self.other.recv()
            while f is not None:
                self.heard.append(f[1])
                f = self.other.recv()
            time.sleep(0.1)

    def cars(self):
        return [hexs(d) for d in self.heard if bytearray(d)[0] & 0x7F != 0x07]

    def take(self, base):
        self.snd.put('base 0x%02x %d' % base)
        self.snd.put('main 1')
        self.run(3, lambda: 'ok main 0x61 0' in self.said)
        self.cluster.show(u'A song with a very long title \xb7 Somebody', time.time())


def main():
    p = subprocess.Popen(['su', 'meego', '-c', '%s -B -c "import sys; sys.path.insert(0, \'%s\'); import cp_can; '
                          'print(cp_can.CanSocket(\'can0\', [276]).receiving)"' % (sys.executable, HERE)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    o = p.communicate()[0]
    check(o.strip().endswith('True'), 'meego may use can0, as Surround\'s service does: %r' % o[-120:])
    base = M.SourceLog().start()
    check(base is not None and base[0] in S.PAINTER, 'the car plays a source of its own: %r' % (base,))
    if base is None or base[0] not in S.PAINTER:
        return 1
    w = World()
    check(w.snd.start(), 'cp_snd.py runs')
    w.run(2)
    print('== ours, before anything of the car\'s was heard')
    w.take(base)
    w.run(6, track=3, secs=61)
    ours = [hexs(d) for d in w.heard if bytearray(d)[0] == 0x07]
    check(ours[:1] == [hexs(M.state_frame(track=3, secs=61))], 'the cluster hears "Jukebox", the track and the time: %r' % ours[:3])
    texts = [x for x in w.said if x.startswith('ok text')]
    check(len(texts) >= 3, 'the line moves: %d texts' % len(texts))
    print('== given back')
    w.cluster.car, w.heard = None, []                            # no frame to replay: only its app can draw it
    w.cluster.off()
    w.snd.put('main 0')
    w.run(5, lambda: bool(w.cars()))
    app = S.PAINTER[base[0]]
    check('ok paint %d' % app in w.said, 'app %d was asked' % app)
    check(bool(w.cars()), 'and drew its source: %r' % w.cars()[:3])
    print('== a crash')
    w.said[:] = []
    w.take(base)
    w.run(2, secs=5)
    w.cluster.on, w.heard = False, []                            # nobody is left to replay or to clear
    w.snd.close(5.0)
    w.run(5, lambda: bool(w.cars()))
    check('ok main 0x%02x %d' % base in w.said and bool(w.cars()), 'cp_snd.py alone: the source and its picture are back: %r' % w.cars()[:3])
    print('RESULT %d failed' % len(FAILS))
    return FAILS and 1 or 0


if __name__ == '__main__':
    sys.exit(main())
