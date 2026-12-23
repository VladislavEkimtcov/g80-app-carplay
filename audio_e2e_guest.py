# -*- coding: utf-8 -*-
"""Emulator only (audio_emulator_e2e.sh): directions over the car's own source, MUTE and SEEK on the wheel, a call, and
the music relay (spec 80 sections 11 and 12) against the real Xorg, UISM, MICOM manager and ALSA. The real
cp_music.py, cp_siri.py, cp_snd.py, cpaudio, cpsiri and cpkeys; the iPhone and the microphone are stand-ins. The
emulated card has no hw:0,1: the music plays on plughw:0,0 here. Guest root, Python 2.6."""
import math
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cp_music as M  # noqa: E402
import cp_siri as V  # noqa: E402
import cp_snd as S  # noqa: E402
import dcard  # noqa: E402
import siri_e2e_guest as G  # noqa: E402
import test_cp_siri as T  # noqa: E402

out, check, until = G.out, G.check, G.until
G.WANT = re.compile(r' KEY P\[F\d\]|MW to Micom\(6\) ?: ?(01 1[02] [0-9A-F ]+[0-9A-F]|04 E2 .{0,30})', re.I)
KM, KV = b'\x31' * 32, b'\x32' * 32
MEDIA = {'type': 100, 'audioFormat': 0x8000, 'audioType': 'media', 'input': None}
NAVI = {'type': 101, 'audioFormat': 0x8000, 'audioType': 'default', 'input': None}
MAP, MAP_END = 'MW to Micom(6) : 01 12 00 02 00 01', 'MW to Micom(6) : 01 12 00 02 00 00'
SAY, SAY_END = MAP, MAP_END              # the same channel, so that the source goes on softer
MUTE, SEEK_NEXT = 63, 64


class Phone(object):
    """One stream. Every packet holds the same whole number of waves: Python is slow here."""
    N = 352

    def __init__(self, enc, port, key, waves, amp):
        self.enc, self.port, self.key, self.i = enc, port, key, 0
        self.u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        v = [int(amp * math.sin(2 * math.pi * waves * j / self.N)) for j in range(self.N)]
        self.tone = b''.join([struct.pack('>hh', x, x) for x in v])

    def run(self, secs, quiet=False, go_on=lambda: True):
        t, pcm = time.time(), b'\0' * (4 * self.N) if quiet else self.tone
        for k in range(int(secs * 48000 / self.N)):
            if not go_on():
                return
            h = struct.pack('>BBHII', 0x80, 0x60, self.i & 0xFFFF, (self.i * self.N) & 0xFFFFFFFF, 0x1234)
            n8 = struct.pack('<Q', self.i)
            self.u.sendto(h + self.enc(self.key, b'\0' * 4 + n8, pcm, h[4:12]) + n8, ('::1', self.port))
            self.i += 1
            d = t + (k + 1) * self.N / 48000.0 - time.time()
            if d > 0:
                time.sleep(d)


class World(object):
    def __init__(self):
        self.nat = dcard.Native(os.path.join(HERE, 'libcpchacha.so'))
        self.log, self.pressed, self.media, self.playing = [], [], None, False
        self.m = M.make(os.path.join(HERE, 'cpaudio'), dev='plughw:0,0', pause=lambda: self.pressed.append('pause'),
                        log=self.say, outdir=HERE, on=False, navi=True)
        self.s = V.make(os.path.join(HERE, 'cpsiri'), os.path.join(HERE, 'cpkeys'), lambda a: True, lambda: True,
                        speech=self.m.speech, log=self.say, outdir=HERE, on=False, sound=True, mic_status=None, clock_ioctl=0,
                        recorder='exec %s %s mic' % (sys.executable, os.path.join(HERE, 'siri_e2e_guest.py')),
                        extra=lambda: {'mute': self.m.mute_mode(), 'media': int(self.m.holds()), 'call': 0},
                        press=self.press)
        self.key = 0

    def say(self, s):
        self.log.append(s)
        if 'stats' not in s and '-> ' not in s:
            out('     ' + s[:150])

    def press(self, name, down):
        self.pressed.append((name, down))
        if name == 'mute':
            self.m.mute()

    def direction(self, secs=1.5, then=None):
        """A spoken direction as the phone sends it: a stream of its own, silence around the words."""
        self.key += 1
        k = KV[:-1] + struct.pack('B', self.key)
        port = self.m.open_stream(NAVI, k)
        if not port:
            return False
        ph = Phone(self.nat.encrypt, port, k, 6, 6000)
        ph.run(0.8, quiet=True)
        if then:
            t = threading.Timer(0.9, then)
            t.start()
        ph.run(secs)
        ph.run(1.2, quiet=True)
        self.m.teardown([101])
        return True

    def music(self):
        port = self.m.open_stream(MEDIA, KM)
        self.playing = True
        self.media = threading.Thread(target=lambda: Phone(self.nat.encrypt, port, KM, 3, 6000).run(
            300, go_on=lambda: self.playing))
        self.media.start()


def map_voice(on):
    """The car's own map voice opens or closes its channel, sent as the car sends it (meego, session bus)."""
    code = "import sys; sys.path.insert(0, '%s'); import cp_snd as S; S.CHANNEL['map'] = 0; S.dbus_caller()(('map', %d))" % (HERE, on)
    meego(code)


def meego(code):
    """Run a line of Python as the car's user, on its session bus."""
    cmd = M.snd_command()[0]
    env = cmd[-1].split(' exec ')[0]
    f = os.path.join(HERE, 'meego.py')
    open(f, 'w').write(code)
    os.chmod(f, 0o644)
    subprocess.call(cmd[:-1] + ['%s exec %s %s' % (env, sys.executable, f)])


def real_map():
    return subprocess.call('pidof AppNavi >/dev/null', shell=True) == 0


def map_mute(path='/navi_data/UserData/NA/ConfigSetting.dat'):
    """The voice button as the car's AppNavi saved it (docs/54 section 6): 1 = crossed out."""
    try:
        f = open(path, 'rb')
        d = bytearray(f.read())
        f.close()
        return d[0x79]
    except (IOError, OSError, IndexError):
        return None


def face(crossed):
    """The voice of the car's map off or on, by the voice command "Turn guidance off" (voice and bell together). Only with
    the map card in, or there is no AppNavi."""
    if real_map():
        meego("import subprocess; subprocess.call(['dbus-send', '--session', '--type=signal', '/', "
              "'com.MnSOFT.NaviVRComm.FROM_VR_TO_NAVI', 'array:byte:0x03,0x0%d'])" % (not crossed))


def has(lines, what):
    return len([x for x in lines if what in x])


def main():
    b = G.Buttons()
    time.sleep(8)
    t = G.Tail()
    b.press(MUTE)
    got = t.new(2)
    check(has(got, 'KEY P[F5]') == 1, 'key 63 is MUTE to the car (F5): %r' % got)
    b.press(MUTE)                                    # and on again
    t.new(2)
    w = World()
    check(until(lambda: w.s.taken, 15), 'the buttons are taken')
    time.sleep(1.5)
    t.new(0)

    w.direction()
    got = t.new(1.5)
    check(got == [SAY, SAY_END], 'a direction: only the map\'s channel, open and closed; the car\'s source is not touched: %r' % got)
    check('music: cpaudio: player end 0' in w.log or [x for x in w.log if x.endswith('player end 0')], 'and it was played')

    w.direction(2.5, then=lambda: b.press(MUTE))
    got = t.new(2.5)
    check(w.m.vmute and not has(got, 'KEY P'), 'MUTE while it speaks: directions off, the car saw no button: %r' % got)
    w.direction()
    got = t.new(1)
    check(got == [], 'the next one is not heard: %r' % got)
    map_voice(1)
    got = t.new(1.5)
    check(got == [MAP, MAP_END], 'nor the car\'s own map voice: %r' % got)
    b.press(MUTE)
    got = t.new(1.5)
    check(has(got, 'KEY P[F5]') == 1 and w.m.vmute, 'a press while nobody speaks is the car\'s own mute: %r' % got)
    b.press(MUTE)
    t.new(1.5)
    b.press(MUTE, 1.0)
    got = t.new(2.5)
    check(not w.m.vmute and not has(got, 'KEY P') and got[:1] == [SAY], 'held: on again, two notes: %r' % got)
    map_voice(1)
    got = t.new(1)
    map_voice(0)
    check(got == [MAP] and has(t.new(1), MAP_END), 'the map speaks again: %r' % got)
    w.direction()
    got = t.new(1.5)
    check(got == [SAY, SAY_END], 'and so do ours: %r' % got)

    # two voices, two switches: the button on the car's map and CarPlay's own in its menu
    face(1)
    if real_map():
        check(until(lambda: map_mute() == 1, 5), 'the car\'s map is muted')
    t.new(1)
    w.direction()
    got = t.new(1.5)
    check(got == [SAY, SAY_END], 'ours are heard all the same: %r' % got)
    w.m.set_voice(False)
    w.direction()
    got = t.new(1.5)
    check(got == [], 'off in our menu: not heard: %r' % got)
    face(0)
    if real_map():
        check(until(lambda: map_mute() == 0, 5), 'the car\'s map is on again')
    map_voice(1)
    got = t.new(1)
    map_voice(0)
    check(got == [MAP] and has(t.new(1), MAP_END), 'and speaks while ours are off: %r' % got)
    w.direction()
    got = t.new(1.5)
    check(got == [], 'ours stay off: %r' % got)
    w.m.set_voice(True)
    w.direction()
    got = t.new(1.5)
    check(got == [SAY, SAY_END], 'on in our menu: heard: %r' % got)

    # a call
    ph = T.Phone(w.nat, G.KO, G.KI)
    port = w.s.open_stream({'type': 100, 'audioFormat': 16, 'audioType': 'telephony', 'input': True, 'dataPort': ph.port,
                            'in_key': G.KI, 'peer': ('::1', 1, 0, 0)}, G.KO)
    if port:
        ph.talk(port, 4.0)
    st = dict(w.s.stats)
    w.s.teardown([100])
    until(lambda: w.s.state == 'idle', 6)
    ph.close()
    got = t.new(1)
    check(got[:2] == ['MW to Micom(6) : 01 12 00 02 01 01', 'MW to Micom(6) : 01 12 00 02 01 00'] and len(got) == 3 and
          got[2].startswith('MW to Micom(6) : 01 10 00 02') and not got[2].endswith('61 00'),
          'a call: the voice channel, then the car\'s source again: %r' % got)
    check(len(ph.got) > 150 and ph.bad == 0 and st.get('call') == '1' and int(st.get('pkts', 0)) > 300 and st.get('bad') == '0',
          'both ways: %d packets back, %r' % (len(ph.got), st))

    # the relay
    b.press(SEEK_NEXT)
    got = t.new(1.5)
    check(has(got, 'KEY P[F6]') == 1 and ('next', True) not in w.pressed, 'SEEK is the car\'s: %r' % got)
    w.m.set(True)
    w.music()
    check(until(lambda: w.m.holds(), 8), 'music: our source')
    got = t.new(1.5)
    check(has(got, '01 10') == 1 and has(got, '61 00') == 1, 'the car switched to it: %r' % got)
    b.press(SEEK_NEXT)
    got = t.new(1)
    check(w.pressed[-2:] == [('next', True), ('next', False)] and not has(got, 'KEY P'), 'SEEK is the phone\'s: %r' % got)
    w.direction()
    got = t.new(1)
    check(not has(got, '01 12'), 'a direction over the music needs no channel: %r' % got)
    st = dict(w.m.stats)
    check(st.get('m_bad', st.get('bad', '0')) == '0', 'sound: %r' % st)
    w.playing = False
    w.media.join()
    w.m.teardown([100])
    w.m.set(False)
    got = t.new(3)
    check(has(got, '01 10') == 1, 'the car\'s own source again: %r' % got)
    b.press(SEEK_NEXT)
    got = t.new(1.5)
    check(has(got, 'KEY P[F6]') == 1, 'and SEEK: %r' % got)
    w.s.stop()
    w.m.stop()
    check(until(lambda: G.stand_ins() == 0, 4), 'the end gives the buttons back')
    size = sum([os.path.getsize(os.path.join(HERE, f)) for f in os.listdir(HERE) if f.endswith('.err')])
    check(size < 8192, 'no debug lines in the RAM disk (%d bytes)' % size)
    out('RESULT %d passed, %d failed' % tuple(G.RES))
    return 1 if G.RES[1] else 0


if __name__ == '__main__':
    sys.exit(main())
