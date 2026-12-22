# -*- coding: utf-8 -*-
"""Guest half of tile_emulator_e2e.sh (Python 2.6): the shipped CarPlay service on the real Home menu, UISM, session
bus and mount. The launcher (fd 3) and the iPhone (a folder instead of /sys/bus/usb/devices) are stand-ins.

    tile_e2e_guest.py launcher     stays: runs bin/carplay-service, answers it, notes its lines in log.txt
    tile_e2e_guest.py part1|part2  checks; between them the host taps the tile
"""
import hashlib
import os
import signal
import socket
import struct
import subprocess
import sys
import time

D = '/tmp/tile'
APP, DOCS, USB = D + '/carplay', D + '/docs', D + '/usb'
sys.path.insert(0, APP + '/lib')
import cp_tile as T

N = [0, 0]


def check(name, cond, detail=''):
    N[0 if cond else 1] += 1
    print('%s %s%s' % (cond and 'PASS' or 'FAIL', name, not cond and '  <- %s' % (detail,) or ''))


def menu():
    for p in os.listdir('/proc'):
        if p.isdigit():
            try:
                if open('/proc/%s/cmdline' % p).read().split('\0')[0] == T.MENU:
                    return int(p)
            except IOError:
                pass


def as_meego():
    if os.getuid() == 0:
        for e in open('/proc/%d/environ' % menu()).read().split('\0'):
            if e.startswith('DBUS_SESSION_BUS_ADDRESS='):
                os.execvp('su', ['su', 'meego', '-c', "%s='%s' exec python -B %s" % (tuple(e.split('=', 1)) + (' '.join(sys.argv),))])


def text(p):
    try:
        return open(p).read()
    except IOError:
        return ''


def put(p, s):
    f = open(p + '.n', 'w')
    f.write(s)
    f.close()
    os.rename(p + '.n', p)


def wait(cond, secs=8.0):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            return time.time() - t0
        time.sleep(0.03)
    return None


def switch(on):
    put(DOCS + '/config.txt', 'CARPLAY_ON_PLUG=0\nWARM_AT_BOOT=0\nJUKEBOX_TILE=%d\n%s' % (on, '#' * int(time.time() % 50)))
    time.sleep(0.01)


def phone(there):
    d = USB + '/1-1'
    if there:
        os.path.isdir(d) or os.makedirs(d)
        put(d + '/idVendor', '05ac\n')
    else:
        subprocess.call(['rm', '-rf', d])


def helper():
    for p in os.listdir('/proc'):
        if p.isdigit() and 'cp_tile.py' in text('/proc/%s/cmdline' % p):
            return int(p)


def label():
    """'factory', 'ours' or '?': the text file the menu has open."""
    c = T.Car('/tmp', None)
    who = c.menu()
    if c.has_file(who[0], c.qm(who)):
        return 'factory'
    return any([' /' in x and 'text_' in x or x.split()[3] != '00:00' and len(x.split()) > 4 and x.split()[4] in inodes()
                for x in text('/proc/%d/maps' % who[0]).splitlines()]) and 'ours' or '?'


def inodes():
    r = []
    for d, _, fs in os.walk('/tmp/g80carplay_tile'):
        r += [str(os.stat(d + '/' + f).st_ino) for f in fs if f.startswith('text_')]
    return r


def shown():
    return sorted(T.mounts()) == sorted([T.ICON_DIR + '/' + i for i in T.ICONS])


def audio():
    """What the menu last heard of the Jukebox."""
    me = 'AppHomeMenu[%d]' % menu()
    l = [x for x in text(T.CAR_LOG)[-300000:].splitlines() if 'nSource = 1 ' in x and me in x]
    return l and l[-1].rsplit('= ', 1)[1].strip()


def hashes():
    return [hashlib.sha1(text(p)).hexdigest() for p in T.TARGETS if os.path.exists(p)]


def car_event(eid, data):
    """An event as UISM sends it (from our own connection)."""
    import dbus
    T.Car('/tmp', dbus.SessionBus()).event(eid, data)
    time.sleep(0.05)


def launcher():
    if os.fork():                        # su made us a session leader already
        return
    os.setsid()
    for p in (DOCS, USB):
        os.path.isdir(p) or os.makedirs(p)
    switch(1)
    while not os.path.exists(D + '/end'):
        a, b = socket.socketpair()

        def child():
            os.setpgid(0, 0)
            os.dup2(b.fileno(), 3)
        env = dict(os.environ, G80_APP_DIR=APP, G80_DATA_DIR=DOCS, CP_USB_ROOT=USB, CP_ENGINE_PID=D + '/no', CP_POWER_FILE=D + '/power')
        put(D + '/power', 'on')
        p = subprocess.Popen(['/bin/sh', APP + '/bin/carplay-service'], env=env, preexec_fn=child, stderr=open(D + '/svc_err.txt', 'a'))
        b.close()
        put(D + '/svc.pid', str(p.pid))
        a.sendall('hello g80svc/1 1\n')
        f = a.makefile('r')
        while 1:
            line = f.readline()
            if not line:
                break
            open(D + '/log.txt', 'a').write('%.2f %s' % (time.time(), line))
            a.sendall({'open': 'ok opened', 'rw': 'rw-ok', 'ro': 'ro-ok'}.get(line.strip(), 'ok') + '\n')
        p.wait()
        time.sleep(3)


def part1():
    check('service up, switch on, no iPhone: the helper runs, nothing is laid over the car', wait(helper, 25) is not None
          and T.mounts() == [] and label() == 'factory')
    if not helper():
        print(text(D + '/svc_err.txt')[-800:] + text(DOCS + '/service.log')[-800:] + text('/tmp/g80carplay_tile/err.txt')[-800:])
        return
    print('INFO list of sources from the log: ' + T.template_from_log(text(T.CAR_LOG), menu()).encode('hex'))
    put(D + '/hashes', '\n'.join(hashes()))
    phone(True)
    t = wait(shown, 10)
    check('iPhone there: the three pictures are laid over (%s s)' % t, t is not None, text(DOCS + '/service.log')[-600:])
    check('the menu has our text, and its text file is uncovered again', wait(lambda: label() == 'ours', 3) is not None
          and not [m for m in T.mounts() if m.endswith('.qm')], label())
    check('the menu was told of a Jukebox with music', wait(lambda: audio() == '1', 5) is not None, audio())


def part2():
    got = [x for x in text(D + '/log.txt').splitlines() if x.endswith(' open')]
    print('INFO ' + ' '.join(got))
    check('ONE tap on the tile = one "open" to the launcher', len(got) == 1, text(D + '/log.txt')[-300:])
    t = T.template_from_log(text(T.CAR_LOG), menu())
    # the car's own list again (it hides the tile), then ours after it
    car_event(900, T.with_tile(t, False))
    check('the car sends its list again: the tile comes back by itself', wait(lambda: audio() == '1', 4) is not None, audio())
    car_event(8, T.lang_payload(22))
    time.sleep(1.5)
    put(D + '/lang', '')
    check('another language: our text again', wait(lambda: label() == 'ours', 5) is not None and shown(), label())
    car_event(8, T.lang_payload(7))
    check('and back', wait(lambda: label() == 'ours' and shown(), 5) is not None, label())
    # a card update: the process UISM starts
    put('/tmp/tile_AppUpgrade', '#!/bin/bash\nsleep 6\n')
    p = subprocess.Popen(['/bin/bash', '/tmp/tile_AppUpgrade', '-SD'])
    t = wait(lambda: T.mounts() == [], 4)
    check('a card update starts: all pictures off after %s s' % t, t is not None and t < 2.5)
    check('and the menu has its own text', wait(lambda: label() == 'factory' and audio() == '0', 4) is not None, (label(), audio()))
    p.wait()
    check('the tile is back after the update', wait(shown, 12) is not None)
    # the real thing in the way of it all: music on the Jukebox
    t = T.template_from_log(text(T.CAR_LOG), menu())
    wait(lambda: label() == 'ours' and audio() == '1', 5)
    car_event(900, T.with_tile(t, True))
    check('music on the Jukebox: the car\'s own tile, picture and text', wait(lambda: T.mounts() == [] and label() == 'factory', 5)
          is not None and audio() == '1', (T.mounts(), label(), audio()))
    car_event(900, T.with_tile(t, False))
    check('Jukebox emptied: ours', wait(lambda: shown() and label() == 'ours', 5) is not None)
    os.kill(helper(), signal.SIGKILL)
    t = wait(lambda: T.mounts() == [], 4)
    check('helper killed: pictures off after %s s' % t, t is not None)
    check('and the tile is back by itself', wait(lambda: shown() and label() == 'ours', 12) is not None, label())
    os.killpg(int(text(D + '/svc.pid')), signal.SIGKILL)
    t = wait(lambda: T.mounts() == [] and label() == 'factory', 4)
    check('card pulled (the service\'s group killed): all back after %s s' % t, t is not None, (T.mounts(), label()))
    check('the tile is hidden', wait(lambda: audio() == '0', 3) is not None, audio())
    check('no helper left', wait(lambda: helper() is None, 3) is not None)
    check('service started again: the tile is back', wait(lambda: shown() and label() == 'ours', 25) is not None)
    switch(0)
    open(D + '/end', 'w').close()
    check('switch off: all back', wait(lambda: T.mounts() == [] and label() == 'factory' and audio() == '0', 8) is not None,
          (T.mounts(), label(), audio()))
    check('switch off: the helper is gone', wait(lambda: helper() is None, 4) is not None)
    check('the car\'s seven files are what they were', '\n'.join(hashes()) == text(D + '/hashes'))
    check('no error output', text('/tmp/g80carplay_tile/err.txt') + text(D + '/svc_err.txt') == '',
          (text('/tmp/g80carplay_tile/err.txt') + text(D + '/svc_err.txt'))[-500:])


as_meego()
{'launcher': launcher, 'part1': part1, 'part2': part2}[sys.argv[1]]()
if sys.argv[1] != 'launcher':
    print('RESULT %s: %d passed, %d failed' % (sys.argv[1], N[0], N[1]))
