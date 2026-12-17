#!/usr/bin/env python3
"""Build and check the decoder pre-warm clip (docs/31 section 5.7). Host only (Mac, Python 3,
cc, ffmpeg, ffprobe).

    make_prewarm.py synth <out.h264>
    make_prewarm.py build <x8-report-dir> <out.h264>
    make_prewarm.py check <clip.h264>

synth: a clip of darkness made from nothing (SPLIT_PLAN.md B4; what the CarPlay app ships): ffmpeg's
libx264, 30 black 1280x720 pictures (one IDR, then P), High profile level 3.2, CABAC, 8x8 transform,
4 reference frames, no B pictures, full range BT.709: the iPhone's SPS/PPS choices (Excursion 8 capture)
except pic_order_cnt_type 2 (x264 without B pictures). x264's version SEI is removed. Same bytes on
every run with the same ffmpeg.

build: decrypts the excursion 8 v2 screen capture (dcard.decrypt_to_annexb with a host build of
cpchacha.c), and keeps the SPS/PPS + IDR and the following pictures while they are black (the
phone starts a session with black pictures; the v2 capture has 33). Loop-safe: starts with
SPS/PPS + IDR. check: 1280x720, High profile, level <= 4.1, ffmpeg decodes every picture, mean
luma < 24, size < 200 KB. Last line: "prewarm OK ..." or "prewarm FAIL ...".
"""
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(REPO, 'tools', 'decodecard'))
sys.path.insert(0, os.path.join(REPO, 'tools', 'excursion8'))
import dcard  # noqa: E402
import x15_view as V  # noqa: E402

LABEL = 'stream110_C1_10'
MAX_PICTURES = 60
BLACK = 24.0


def build_lib():
    out = os.path.join(tempfile.mkdtemp(prefix='x15lib'), 'libcpchacha.so')
    subprocess.check_call(['cc', '-O2', '-shared', '-fPIC', '-Wall', '-Werror', '-o', out,
                           os.path.join(REPO, 'tools', 'decodecard', 'cpchacha.c')])
    return out


def lumas(path):
    """Mean luma (YAVG) of every decoded picture."""
    r = subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-i', path, '-vf',
                        'signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-', '-f', 'null', '-'],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return [float(m) for m in re.findall(r'YAVG=([0-9.]+)', r.stdout.decode())], r.stderr.decode()


def check(path):
    problems = []
    size = os.path.getsize(path)
    data = open(path, 'rb').read()
    units = V.split_annexb_units(data)
    pr = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries',
                         'stream=width,height,profile,level', '-of', 'default=nw=1', path],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
    info = dict([l.split('=', 1) for l in pr.splitlines() if '=' in l])
    if info.get('width') != '1280' or info.get('height') != '720':
        problems.append('size %sx%s' % (info.get('width'), info.get('height')))
    if info.get('profile') != 'High':
        problems.append('profile %s' % info.get('profile'))
    try:
        if int(info.get('level', '99')) > 41:
            problems.append('level %s' % info.get('level'))
    except ValueError:
        problems.append('level %r' % info.get('level'))
    ys, err = lumas(path)
    if len(ys) != len(units):
        problems.append('decoded %d of %d pictures' % (len(ys), len(units)))
    if err.strip():
        problems.append('ffmpeg errors: %s' % err.strip()[:200])
    mean = sum(ys) / len(ys) if ys else 999
    if mean >= BLACK:
        problems.append('mean luma %.1f' % mean)
    if size >= 200 * 1024:
        problems.append('size %d bytes' % size)
    if not data.startswith(b'\x00\x00\x00\x01') or (data[4] & 0x1f) != 7:
        problems.append('does not start with an SPS')
    ok = not problems
    print('prewarm %s: %d pictures, %d bytes, %sx%s %s level %s, mean luma %.1f%s' % (
        'OK' if ok else 'FAIL', len(units), size, info.get('width'), info.get('height'), info.get('profile'),
        info.get('level'), mean, '' if ok else ' -- ' + '; '.join(problems)))
    return 0 if ok else 1


SYNTH_PICTURES = 30
SYNTH_X264 = ('bframes=0:ref=4:keyint=600:min-keyint=600:scenecut=0:fullrange=on:colorprim=bt709:'
              'transfer=bt709:colormatrix=bt709:cabac=1:8x8dct=1')


def synth(out):
    cmd = ['ffmpeg', '-hide_banner', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=1280x720:r=30',
           '-frames:v', str(SYNTH_PICTURES), '-pix_fmt', 'yuv420p', '-color_range', 'pc', '-c:v', 'libx264',
           '-threads', '1', '-profile:v', 'high', '-level', '3.2', '-preset', 'medium', '-tune', 'stillimage',
           '-x264-params', SYNTH_X264, '-bsf:v', 'filter_units=remove_types=6', '-f', 'h264', out]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode != 0 or not os.path.exists(out):
        print('prewarm FAIL: ffmpeg (needs libx264): %s' % r.stdout.decode()[-300:])
        return 1
    data = open(out, 'rb').read()
    units = V.split_annexb_units(data)
    sei = [pl for _sc, pl in V._nal_starts(data) if pl < len(data) and (data[pl] & 0x1f) == 6]
    if len(units) != SYNTH_PICTURES or sei:
        print('prewarm FAIL: %d pictures, %d SEI left in' % (len(units), len(sei)))
        return 1
    return check(out)


def build(rep, out):
    lib = dcard.Native(build_lib())
    key = bytes.fromhex(dcard.read_stream_key(os.path.join(rep, 'keys.txt'), LABEL))
    cap = open(os.path.join(rep, 'streams', 'screen_%s.bin' % LABEL), 'rb').read()
    annexb, st = dcard.decrypt_to_annexb(cap, key, lib.decrypt)
    if st['bad']:
        print('prewarm FAIL: %d frames do not decrypt' % st['bad'])
        return 1
    units = V.split_annexb_units(annexb)
    tmp = tempfile.mkdtemp(prefix='x15pw')
    head = os.path.join(tmp, 'head.h264')
    open(head, 'wb').write(b''.join(units[:MAX_PICTURES + 1]))
    ys, _err = lumas(head)
    n = 0
    while n < len(ys) and n < MAX_PICTURES and ys[n] < BLACK:
        n += 1
    if n == 0:
        print('prewarm FAIL: the first picture is not black')
        return 1
    open(out, 'wb').write(b''.join(units[:n]))
    return check(out)


if __name__ == '__main__':
    a = sys.argv[1:]
    if len(a) == 2 and a[0] == 'synth':
        sys.exit(synth(a[1]))
    if len(a) == 3 and a[0] == 'build':
        sys.exit(build(a[1], a[2]))
    if len(a) == 2 and a[0] == 'check':
        sys.exit(check(a[1]))
    sys.stderr.write(__doc__)
    sys.exit(2)
