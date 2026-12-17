# -*- coding: utf-8 -*-
"""Excursion 14: live CarPlay on the head unit (Python 2.6 on the car; Python 3 for host tests).

    x14_live.py run   <report-dir> <seconds> <ready-file> <state-dir>   car: excursion 8's receiver
    x14_live.py sim   <report-dir> <seconds> <sim-dir>                  emulator: a simulated phone
    x14_live.py tones <out-dir>                                         write the tone test WAVs
    x14_live.py endian <pcm-file>                                       guess S16_LE / S16_BE

The receiver is excursion 8's (tools/excursion8/x8_receiver.py), unchanged on the wire: same
/info, same pairing, same SETUP answers (docs/30 section 7.4). Excursion 14 adds, through the
receiver's hooks:

  video  every screen frame is decrypted (native ChaCha20-Poly1305, libcpchacha.so from the
         decode card), turned into Annex-B and written to a FIFO that x14_view.py's decoder
         reads (the T3/T8 chain proven on the car: docs/13 section 18.6)
  touch  x14_view.py sends "D x y" / "M x y" / "U x y" lines over UDP (127.0.0.1) and this
         sends them to the phone as hidSendReport on uuid 1 (docs/30 section 7.1)
  media  one Next-track press on uuid 2 (index 4, then release 0) late in the session
  audio  each audio stream (RTP: [12-byte header][ciphertext][tag 16][nonce 8 LE], AAD =
         header[4:12], key = the stream's output key; lvalen91/carplayd stream.rs) is saved
         (encrypted and decrypted), and PCM 48 kHz stereo is played live with aplay
  keys   "K" from the viewer (decoder restarted) sends forceKeyFrame (carplayd events.rs)

Configuration comes from the environment (the card's AppUpgrade sets it):
  X14_LIB          libcpchacha.so path, or '-' for pure Python (too slow for live video)
  X14_FIFO         video FIFO (default /tmp/g80x14/video.fifo)
  X14_STATUS       status file read by the viewer (waiting/session/video/ended)
  X14_TOUCH_PORT   UDP port for the viewer's touch lines (default 47014)
  X14_AUDIO_CMD    live audio player, %(fmt)s %(rate)s %(ch)s %(dev)s filled in; empty = off
  X14_AUDIO_DEV    ALSA device for the player (default plughw:0,1, the router's sink)
  X14_BUTTON_AT    seconds after the first video frame for the Next-track test (0 = off)
"""
import binascii
import errno
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, '..', 'excursion8'), os.path.join(HERE, '..', 'decodecard'),
          os.path.join(HERE, '..', 'excursion6'), os.path.join(HERE, '..', 'excursion2'),
          os.path.join(HERE, '..', '..', 'carplay', 'hu')):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)
import x8_receiver as X8  # noqa: E402
import cp_crypto as C  # noqa: E402
import bplist as BP  # noqa: E402
import dcard  # noqa: E402

A = X8.A
X14_VERSION = 1
TOUCH_W, TOUCH_H = X8.SCREEN_W, X8.SCREEN_H
PCM_SAVE_MAX = 8 * 1024 * 1024          # decrypted audio kept per stream (about 44 s of 48k stereo)
OP5_SAVE = 20


def env(name, default):
    v = os.environ.get(name)
    return default if v is None else v


def nal_types(annexb):
    """NAL unit types in an Annex-B buffer (4-byte start codes, as built by dcard)."""
    out, i, b = [], 0, bytearray(annexb)
    while True:
        i = bytes(b).find(b'\x00\x00\x00\x01', i)
        if i < 0 or i + 4 >= len(b):
            return out
        out.append(b[i + 4] & 0x1f)
        i += 4


def is_idr(annexb):
    return 5 in nal_types(annexb)


def touch_report(down, x, y):
    x = max(0, min(TOUCH_W, int(x)))
    y = max(0, min(TOUCH_H, int(y)))
    return bytearray([1 if down else 0, x & 0xff, x >> 8, y & 0xff, y >> 8])


def audio_format(fmt):
    """(codec, rate, channels) from an AirPlay audioFormat bit mask (carplayd session.rs)."""
    fmt = fmt or 0
    if fmt & (1 << 15):
        return 'pcm', 48000, 2
    if fmt == (1 << 4):
        return 'pcm', 16000, 1
    table = {1 << 22: ('aac-lc', 44100, 2), 1 << 23: ('aac-lc', 48000, 2),
             1 << 24: ('aac-eld', 44100, 2), 1 << 25: ('aac-eld', 48000, 2),
             1 << 26: ('aac-eld', 16000, 1), 1 << 27: ('aac-eld', 24000, 1)}
    return table.get(fmt, ('unknown', 0, 0))


def guess_endian(pcm):
    """'S16_LE' or 'S16_BE': real audio is smooth, the wrong byte order is not. Compares the mean
    step between neighbouring samples read both ways. None while the buffer is silent/too short."""
    pcm = bytes(pcm)
    n = len(pcm) // 2
    if n < 2000:
        return None
    le = struct.unpack('<%dh' % n, pcm[:2 * n])
    be = struct.unpack('>%dh' % n, pcm[:2 * n])
    if max(abs(v) for v in le[:4000]) < 64 and max(abs(v) for v in be[:4000]) < 64:
        return None                                     # silence: decides nothing

    def roughness(s):
        return sum(abs(s[i] - s[i - 2]) for i in range(2, len(s))) / float(len(s))   # stereo: step 2
    return 'S16_LE' if roughness(le) <= roughness(be) else 'S16_BE'


# ------------------------------------------------------------------ video out
class VideoOut(object):
    """Annex-B units into the FIFO the viewer's gst-launch reads.

    A writer thread does blocking writes so a slow decoder pushes back on the queue, not on the
    receiver. If the queue passes max_queue (decoder stalled) or the reader went away, everything
    queued is dropped and the next unit written is the last SPS/PPS and then an IDR: P-frames
    before the next IDR are dropped (they cannot be decoded). request_keyframe() is asked for one
    (forceKeyFrame), because the iPhone sends an IDR only at stream start."""

    def __init__(self, path, request_keyframe=None, max_queue=300, log=None):
        self.path, self.request_keyframe, self.max_queue = path, request_keyframe, max_queue
        self.log = log or A.log
        self.q = []
        self.cv = threading.Condition()
        self.config = None
        self.wait_idr = False
        self.quit = False
        self.fd = None
        self.st = {'units_in': 0, 'units_written': 0, 'dropped': 0, 'resyncs': 0, 'max_queue': 0,
                   'write_ms_max': 0.0, 'opens': 0, 'first_write': None}
        t = threading.Thread(target=self._writer)
        t.daemon = True
        t.start()

    def put(self, unit, kind):
        """kind: 'config' (SPS/PPS), 'idr', 'p'."""
        self.cv.acquire()
        try:
            self.st['units_in'] += 1
            if kind == 'config':
                self.config = unit
            if self.wait_idr and kind == 'p':
                self.st['dropped'] += 1
                return
            if kind == 'idr':
                self.wait_idr = False
            self.q.append((unit, kind))
            if len(self.q) > self.st['max_queue']:
                self.st['max_queue'] = len(self.q)
            if len(self.q) > self.max_queue:
                self._resync('queue over %d units (decoder stalled)' % self.max_queue)
            self.cv.notify()
        finally:
            self.cv.release()

    def resync(self, why):
        self.cv.acquire()
        try:
            self._resync(why)
        finally:
            self.cv.release()

    def _resync(self, why):
        """Caller holds the lock."""
        self.st['dropped'] += len(self.q)
        self.st['resyncs'] += 1
        self.q = []
        if self.config is not None:
            self.q.append((self.config, 'config'))
        self.wait_idr = True
        self.log('video: resync (%s); waiting for an IDR' % why)
        if self.request_keyframe:
            threading.Thread(target=self.request_keyframe).start()

    def stop(self):
        self.cv.acquire()
        self.quit = True
        self.cv.notify()
        self.cv.release()

    def _open(self):
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            if e.errno in (errno.ENXIO, errno.ENOENT):       # no reader yet / no FIFO yet
                return None
            raise
        import fcntl
        fl = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, fl & ~os.O_NONBLOCK)
        self.st['opens'] += 1
        return fd

    def _writer(self):
        while True:
            self.cv.acquire()
            try:
                while not self.q and not self.quit:
                    self.cv.wait(0.5)
                if self.quit:
                    break
                unit, kind = self.q.pop(0)
            finally:
                self.cv.release()
            while self.fd is None and not self.quit:
                self.fd = self._open()
                if self.fd is None:
                    time.sleep(0.2)
                elif self.st['opens'] > 1:                       # a new reader: start clean
                    self.resync('decoder reopened the FIFO')
                    unit = None
            if unit is None or self.fd is None:
                continue
            t = time.time()
            try:
                view = memoryview(unit) if sys.version_info[0] >= 3 else buffer(unit)  # noqa: F821
                done = 0
                while done < len(unit):
                    done += os.write(self.fd, view[done:])
            except OSError as e:
                self.log('video: write failed (%r); reopening' % (e,))
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None
                continue
            ms = (time.time() - t) * 1000.0
            if ms > self.st['write_ms_max']:
                self.st['write_ms_max'] = ms
            self.st['units_written'] += 1
            if self.st['first_write'] is None:
                self.st['first_write'] = time.time()
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass


# ------------------------------------------------------------------ audio out
class AudioStream(object):
    """One audio stream: decrypt, save, and (PCM 48k) play live through X14_AUDIO_CMD."""

    def __init__(self, rx, label, meta):
        self.rx, self.label, self.meta = rx, label, meta
        self.key = X8.stream_keys(rx.shared or bytearray(32), meta.get('scid') or 0)[0]
        self.codec, self.rate, self.ch = audio_format(meta.get('audioFormat'))
        self.n = self.ok = self.bad = 0
        self.aad_mode = None
        self.pcm_saved = 0
        self.pcm_f = None
        self.head = bytearray()
        self.endian = None
        self.player = None
        self.player_state = 'off'
        A.log('%s: audio %s %d Hz %d ch, audioType %r' % (label, self.codec, self.rate, self.ch,
                                                           meta.get('audioType')))

    def decrypt(self, pkt):
        pkt = bytearray(pkt)
        if len(pkt) < 12 + 16 + 8:
            return None
        body = pkt[12:]
        nonce = b'\x00' * 4 + bytes(body[-8:])
        ct = body[:-8]
        modes = [self.aad_mode] if self.aad_mode else ['ts_ssrc', 'header12']
        for m in modes:
            aad = pkt[4:12] if m == 'ts_ssrc' else pkt[:12]
            pt = self.rx.decrypt(self.key, nonce, ct, aad)
            if pt is not None:
                if self.aad_mode is None:
                    self.aad_mode = m
                    A.log('%s: audio decrypts with AAD %s' % (self.label, m))
                return pt
        return None

    def feed(self, pkt):
        self.n += 1
        pt = self.decrypt(pkt)
        if pt is None:
            self.bad += 1
            if self.bad in (1, 10, 100):
                A.log('%s: audio packet %d does not decrypt (%d bad so far)' % (self.label, self.n, self.bad))
            return
        self.ok += 1
        if self.pcm_saved < PCM_SAVE_MAX:
            if self.pcm_f is None:
                ext = 'pcm' if self.codec == 'pcm' else 'au'
                self.pcm_f = open(os.path.join(self.rx.outdir, 'streams', '%s.%s' % (self.label, ext)), 'wb')
            if self.codec != 'pcm':                      # keep AU boundaries for the Mac
                self.pcm_f.write(struct.pack('<I', len(pt)))
            self.pcm_f.write(pt)
            self.pcm_saved += len(pt)
            if self.pcm_saved >= PCM_SAVE_MAX:
                self.pcm_f.close()
        if self.codec == 'pcm' and self.rate == 48000 and self.rx.audio_cmd:
            self.play(pt)

    def play(self, pt):
        if self.player_state in ('failed', 'closed'):
            return
        if self.endian is None:
            self.head += bytearray(pt)
            self.endian = guess_endian(self.head)
            if self.endian is None and len(self.head) < 48000 * 4 * 3:
                return                                    # wait for sound (up to 3 s of data)
            self.endian = self.endian or 'S16_LE'
            A.log('%s: live audio byte order %s' % (self.label, self.endian))
            pt, self.head = bytes(self.head), bytearray()
        if self.player is None:
            cmd = self.rx.audio_cmd % {'fmt': self.endian, 'rate': self.rate, 'ch': self.ch,
                                       'dev': self.rx.audio_dev}
            try:
                errf = open(os.path.join(self.rx.outdir, '%s_player.txt' % self.label), 'ab')
                self.player = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE, stdout=errf,
                                               stderr=errf)
                self.player_state = 'playing'
                self.rx.note('%s_player' % self.label, 'started: %s' % cmd)
                A.log('%s: live audio: %s' % (self.label, cmd))
            except Exception as e:
                self.player_state = 'failed'
                self.rx.note('%s_player' % self.label, 'start failed: %r' % (e,))
                return
        try:
            self.player.stdin.write(pt)
        except (IOError, OSError) as e:
            self.player_state = 'failed'
            rc = self.player.poll()
            self.rx.note('%s_player' % self.label, 'stopped (rc %r, %r)' % (rc, e))
            A.log('%s: live audio player stopped: rc %r %r' % (self.label, rc, e))

    def close(self):
        if self.pcm_f is not None and not self.pcm_f.closed:
            self.pcm_f.close()
        if self.player is not None and self.player_state == 'playing':
            try:
                self.player.stdin.close()
            except Exception:
                pass
            self.player_state = 'closed'
        self.rx.note('%s_decrypted' % self.label, '%d/%d aad=%s' % (self.ok, self.n, self.aad_mode))


# ------------------------------------------------------------------ the live receiver
class Live(X8.Receiver):
    def __init__(self, outdir, store, signer=None, cert=None, port=5000, lib=None, fifo=None,
                 status=None, touch_port=None, audio_cmd=None, audio_dev=None, button_at=None):
        X8.Receiver.__init__(self, outdir, store, signer, cert, port)
        lib = env('X14_LIB', '-') if lib is None else lib
        self.decrypt = dcard.python_decrypt
        if lib != '-':
            try:
                self.decrypt = dcard.Native(lib).decrypt
            except Exception as e:
                A.log('native library %s: %r; using pure Python (slow)' % (lib, e))
        self.note('x14_decrypt', 'pure python' if self.decrypt is dcard.python_decrypt else 'native')
        self.status_path = env('X14_STATUS', '/tmp/g80x14/status') if status is None else status
        self.video = VideoOut(env('X14_FIFO', '/tmp/g80x14/video.fifo') if fifo is None else fifo,
                              self.request_keyframe)
        self.audio_cmd = env('X14_AUDIO_CMD', 'aplay -q -D %(dev)s -t raw -f %(fmt)s -r %(rate)s -c %(ch)s') \
            if audio_cmd is None else audio_cmd
        self.audio_dev = env('X14_AUDIO_DEV', 'plughw:0,1') if audio_dev is None else audio_dev
        self.button_at = float(env('X14_BUTTON_AT', '120') if button_at is None else button_at)
        self.streams = {}            # label -> {'key', 'ctr', 'nal_len'}
        self.audio = {}
        self.op5 = {}
        self.video_t0 = None
        self.last_kf = 0.0
        self.kf_later = False                    # a deferred forceKeyFrame is pending
        self.touch_down = None
        self.touch_n = {'D': 0, 'M': 0, 'U': 0, 'sent_fail': 0}
        self.touch_log = open(os.path.join(outdir, 'touch.txt'), 'a')
        self.t0 = time.time()
        self.frame_hook = self.on_frame
        self.audio_hook = self.on_audio
        self.audio_save_packets = 4000
        self.set_status('waiting')
        self.touch_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.touch_sock.bind(('127.0.0.1', int(env('X14_TOUCH_PORT', '47014') if touch_port is None else touch_port)))
        self.touch_sock.settimeout(0.5)
        self.touch_port = self.touch_sock.getsockname()[1]
        self.spawn(self.touch_loop)
        if self.button_at > 0:
            self.spawn(self.button_test)

    def set_status(self, word):
        try:
            f = open(self.status_path + '.new', 'w')
            f.write(word + '\n')
            f.close()
            os.rename(self.status_path + '.new', self.status_path)
        except Exception as e:
            A.log('status %s: %r' % (word, e))

    # -- video
    def on_frame(self, label, scid, op, hdr, body):
        s = self.streams.get(label)
        if s is None:
            s = {'key': X8.stream_keys(self.shared or bytearray(32), scid)[0], 'ctr': 0, 'nal_len': 4,
                 'bad': 0, 'ok': 0}
            self.streams[label] = s
            if self.video_t0 is None:          # a later stream (phone re-SETUP) keeps 'video'
                self.set_status('session')
        if op == 1:
            cfg, s['nal_len'] = dcard.avcc_config_to_annexb(body)
            if cfg:
                self.video.put(cfg, 'config')
            else:
                A.log('%s: config frame is not avcC (%d bytes, hevc flag %d)' % (label, len(body), hdr[6] & 8))
            return
        if op == 5:
            n = self.op5.get(label, 0) + 1
            self.op5[label] = n
            if n <= OP5_SAVE:
                f = open(os.path.join(self.outdir, 'streams', 'op5_%s.bin' % label), 'ab')
                f.write(C.B(hdr) + C.B(body))
                f.close()
            return
        if op != 0 or len(body) < 16:
            return
        pt = self.decrypt(s['key'], dcard.nonce_counter(s['ctr']), C.B(body), C.B(hdr))
        s['ctr'] += 1
        if pt is None:
            s['bad'] += 1
            if s['bad'] in (1, 10, 100):
                A.log('%s: frame %d does not decrypt (%d bad)' % (label, s['ctr'] - 1, s['bad']))
            return
        s['ok'] += 1
        unit = dcard.avcc_to_annexb(pt, s['nal_len'])
        self.video.put(unit, 'idr' if is_idr(unit) else 'p')
        if self.video_t0 is None:
            self.video_t0 = time.time()
            self.note('x14_first_video_s', round(self.video_t0 - self.t0, 2))
            A.log('%s: first video frame decrypted and queued' % label)
            self.set_status('video')

    def request_keyframe(self):
        """At most one forceKeyFrame a second. A request inside that second is sent when it ends, not
        dropped: on the car (2026-12-12) a decoder restarted 0.5 s after the last request got no key
        frame at all and the picture stayed dark until the next reverse (docs/47 section 8)."""
        wait = self.last_kf + 1.0 - time.time()
        if wait > 0:
            if not self.kf_later:
                self.kf_later = True
                threading.Thread(target=self._keyframe_later, args=(wait,)).start()
            return
        self.last_kf = time.time()
        ok = self.send_event({'type': 'forceKeyFrame'})
        self.bump('x14_keyframe_requests')
        A.log('forceKeyFrame sent: %s' % ok)

    def _keyframe_later(self, wait):
        time.sleep(wait + 0.01)
        self.kf_later = False
        if not self.quit:
            self.request_keyframe()

    # -- audio
    def on_audio(self, label, meta, pkt):
        a = self.audio.get(label)
        if a is None:
            a = self.audio[label] = AudioStream(self, label, meta)
        a.feed(pkt)

    # -- touch
    def touch_loop(self):
        last_m = 0.0
        while not self.quit:
            try:
                d = self.touch_sock.recv(256)
            except socket.timeout:
                continue
            except Exception:
                break
            parts = d.decode('ascii', 'replace').split()
            if not parts:
                continue
            k = parts[0]
            if k == 'K':
                self.video.resync('viewer restarted the decoder')
                continue
            if k == 'S' and len(parts) >= 3:             # a press on the viewer's strip: logged only
                if A.logging_open():
                    self.touch_log.write('%.3f S %s %s -> strip (not sent)\n' % (time.time() - self.t0, parts[1], parts[2]))
                    self.touch_log.flush()
                continue
            if k not in ('D', 'M', 'U') or len(parts) < 3:
                continue
            try:
                x, y = int(float(parts[1])), int(float(parts[2]))
            except ValueError:
                continue
            if k == 'D' and x == 0 and y == 0:
                continue                         # touch-cleanup sentinel (docs/30 section 1.2)
            if k == 'M':
                if self.touch_down is None or time.time() - last_m < 0.016:
                    continue
                last_m = time.time()
            if k == 'U' and self.touch_down is None:
                continue
            self.touch(k, x, y)

    def touch(self, k, x, y):
        down = k != 'U'
        rep = touch_report(down, x, y)
        ok = self.send_hid(1, rep)
        self.touch_down = (x, y) if down else None
        self.touch_n[k] += 1
        if not ok:
            self.touch_n['sent_fail'] += 1
        if A.logging_open():
            self.touch_log.write('%.3f %s %d %d -> %s %s\n' % (time.time() - self.t0, k, x, y, X8.hx(rep),
                                                             'sent' if ok else 'NOT SENT'))
            self.touch_log.flush()

    def button_test(self):
        while not self.quit and (self.video_t0 is None or time.time() - self.video_t0 < self.button_at):
            time.sleep(0.5)
        if self.quit:
            return
        a = self.send_hid(2, [4])
        time.sleep(0.15)
        b = self.send_hid(2, [0])
        self.note('x14_button_next', 'sent' if (a and b) else 'not sent')
        A.log('media button Next (uuid 2, index 4 then 0) at %.1f s after first video: %s %s'
              % (time.time() - self.video_t0, a, b))

    # -- end
    def stop(self):
        if getattr(self, '_stopped', False):
            return
        self._stopped = True
        if self.touch_down is not None:
            self.touch('U', self.touch_down[0], self.touch_down[1])     # never leave a finger down
        for a in self.audio.values():
            a.close()
        self.video.stop()
        st = self.video.st
        self.note('x14_video', 'in %d written %d dropped %d resyncs %d max_queue %d write_ms_max %.1f opens %d'
                  % (st['units_in'], st['units_written'], st['dropped'], st['resyncs'], st['max_queue'],
                     st['write_ms_max'], st['opens']))
        for label, s in self.streams.items():
            self.note('x14_%s_frames' % label, 'ok %d bad %d' % (s['ok'], s['bad']))
        for label, n in self.op5.items():
            self.note('x14_%s_op5' % label, n)
        self.note('x14_touch', 'down %d move %d up %d not_sent %d' % (
            self.touch_n['D'], self.touch_n['M'], self.touch_n['U'], self.touch_n['sent_fail']))
        self.set_status('ended')
        try:
            self.touch_sock.close()
        except Exception:
            pass
        self.touch_log.close()
        X8.Receiver.stop(self)


def live_factory(outdir, store, chip, cert, port):
    return Live(outdir, store, chip, cert, port)


# ------------------------------------------------------------------ simulated phone (emulator, host test)
class SimPhone(object):
    """Replays the excursion 8 v2 screen capture into a Live receiver over loopback, with the
    v2 session secret, so the recorded ciphertext decrypts as it did in the car. Also makes an
    encrypted PCM tone on an audio stream and logs every command the receiver sends (touch).

    sim-dir: stream.bin (screen capture), shared.hex (v2 pair-verify secret), scid (v2 stream id)."""

    def __init__(self, rx, simdir, outdir, seconds, fps=30.0, loops=0, audio_secs=6.0, encrypt=None):
        self.rx, self.outdir, self.seconds, self.fps, self.loops = rx, outdir, seconds, fps, loops
        self.capture = open(os.path.join(simdir, 'stream.bin'), 'rb').read()
        self.shared = bytearray(binascii.unhexlify(open(os.path.join(simdir, 'shared.hex')).read().strip()))
        self.scid = int(open(os.path.join(simdir, 'scid')).read().strip())
        self.audio_secs = audio_secs
        self.encrypt = encrypt or (lambda k, n, p, a: C.B(C.aead_encrypt(k, n, p, a)))
        self.events = []
        self.sent_pcm = bytearray()
        self.quit = False

    def run(self):
        rx = self.rx
        rx.shared = self.shared                       # what pair-verify would have set
        t_end = time.time() + self.seconds
        ph = X8._Phone(rx.port)                       # plaintext control: no pair-verify needed
        st, b = ph.req('SETUP', '/sim', BP.dumps({'timingProtocol': 'NTP', 'features': ['mainBuffered']}),
                       'application/x-apple-binary-plist')
        sess = BP.loads(b)
        ev = socket.create_connection(('::1', sess['eventPort']))
        ev.settimeout(0.5)
        ph.req('RECORD', '/sim')
        erk, ewk = X8.event_keys(self.shared)
        self.evch = X8.Channel(ewk, erk)
        t = threading.Thread(target=self.event_loop, args=(ev,))
        t.daemon = True
        t.start()
        if self.audio_secs > 0:
            scid = 4242                                # one RTSP request at a time on the control socket
            st, b = ph.req('SETUP', '/sim', BP.dumps({'streams': [{'type': 100, 'streamConnectionID': scid,
                                                                   'audioFormat': 0x8000, 'audioType': 'media'}]}),
                           'application/x-apple-binary-plist')
            t = threading.Thread(target=self.audio_loop, args=(BP.loads(b)['streams'][0]['dataPort'], scid))
            t.daemon = True
            t.start()
        loop = 0
        while time.time() < t_end and not self.quit and (self.loops == 0 or loop < self.loops):
            st, b = ph.req('SETUP', '/sim', BP.dumps({'streams': [{'type': 110, 'streamConnectionID': self.scid}]}),
                           'application/x-apple-binary-plist')
            port = BP.loads(b)['streams'][0]['dataPort']
            sc = socket.create_connection(('::1', port))
            nxt = time.time()
            for hdr, op, body in dcard.frames(self.capture):
                if time.time() >= t_end or self.quit:
                    break
                sc.sendall(C.B(hdr) + C.B(body))
                if op == 0:
                    nxt += 1.0 / self.fps
                    d = nxt - time.time()
                    if d > 0:
                        time.sleep(d)
            time.sleep(0.3)
            sc.close()
            loop += 1
        self.loops_done = loop
        while time.time() < t_end and not self.quit:      # hold the session (touch testing)
            time.sleep(0.2)
        try:
            ph.req('TEARDOWN', '/sim')
        except Exception:
            pass
        ph.s.close()
        ev.close()

    def event_loop(self, ev):
        buf = bytearray()
        f = open(os.path.join(self.outdir, 'sim_phone_events.txt'), 'a')
        while not self.quit:
            try:
                d = ev.recv(65536)
            except socket.timeout:
                continue
            except Exception:
                break
            if not d:
                break
            pt = self.evch.feed(d)
            if pt is None:
                f.write('DECRYPT FAILED\n')
                break
            buf += pt
            while True:
                req, used = X8.parse_request(buf)
                if not req:
                    break
                buf = buf[used:]
                try:
                    pl = BP.loads(req['body'])
                except Exception:
                    pl = {'type': '?'}
                rep = pl.get('hidReport')
                rep = bytearray(rep) if rep is not None else None
                self.events.append((pl.get('type'), pl.get('uuid'), rep))
                f.write('%.3f %s uuid=%s report=%s\n' % (time.time(), pl.get('type'), pl.get('uuid'),
                                                       X8.hx(rep) if rep is not None else '-'))
                f.flush()
        f.close()

    def audio_loop(self, port, scid):
        key = X8.stream_keys(self.shared, scid)[0]
        u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        frames = 352
        n_pkts = int(self.audio_secs * 48000 / frames)
        t = time.time()
        for i in range(n_pkts):
            if self.quit:
                break
            pcm = bytearray()
            for j in range(frames):
                v = int(6000 * math.sin(2 * math.pi * 440 * (i * frames + j) / 48000.0))
                pcm += struct.pack('<hh', v, v)
            hdr = bytearray([0x80, 0x60]) + bytearray(struct.pack('>HII', i & 0xffff, i * frames, 0x1234))
            nonce8 = struct.pack('<Q', i)
            ct = self.encrypt(C.B(key), b'\x00' * 4 + nonce8, C.B(pcm), C.B(hdr[4:12]))
            u.sendto(C.B(hdr) + ct + nonce8, ('::1', port))
            self.sent_pcm += pcm
            d = t + (i + 1) * frames / 48000.0 - time.time()
            if d > 0:
                time.sleep(d)
        u.close()


def sim(outdir, seconds, simdir):
    A.LOGF = open(os.path.join(outdir, 'x8_receiver.txt'), 'a')
    A.FSYNC = True
    A.log('x14 sim start, %ds, sim dir %s' % (seconds, simdir))
    for d in ('rtsp', 'pairing', 'streams'):
        p = os.path.join(outdir, d)
        if not os.path.isdir(p):
            os.makedirs(p)
    store = X8.Store(os.path.join(outdir, 'sim_state'))
    rx = Live(outdir, store, None, None, port=0)
    rx.start()
    lib = env('X14_LIB', '-')
    enc = None
    if lib != '-':
        try:
            enc = dcard.Native(lib).encrypt
        except Exception as e:
            A.log('sim: native encrypt unavailable: %r' % (e,))
    ph = SimPhone(rx, simdir, outdir, seconds, audio_secs=float(env('X14_SIM_AUDIO', '6')), encrypt=enc)
    try:
        ph.run()
    except Exception:
        import traceback
        A.log('sim phone crashed: %s' % traceback.format_exc())
    ph.quit = True
    rx.stop()
    state = dict(('x8_' + k, v) for k, v in rx.state.items())
    state['sim_loops'] = getattr(ph, 'loops_done', 0)
    state['sim_phone_events'] = ','.join(sorted(set([str(e[0]) for e in ph.events])))
    X8._finish(state)
    return 0


# ------------------------------------------------------------------ tones (audio routing test)
TONES = ((1, 523), (2, 784), (3, 1047))          # C5, G5, C6: tone 1/2/3 are easy to tell apart


def write_tones(outdir):
    import wave
    for n, hz in TONES:
        w = wave.open(os.path.join(outdir, 'tone%d.wav' % n), 'wb')
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        data = bytearray()
        for i in range(48000 * 2):                     # 2 s, soft attack/decay, about -12 dBFS
            env_ = min(1.0, i / 2400.0, (96000 - i) / 2400.0)
            v = int(8000 * env_ * math.sin(2 * math.pi * hz * i / 48000.0))
            data += struct.pack('<hh', v, v)
        w.writeframes(C.B(data))
        w.close()
    return 0


if __name__ == '__main__':
    a = sys.argv[1:]
    if len(a) >= 5 and a[0] == 'run':
        sys.exit(X8.run(a[1], int(a[2]), a[3], a[4], factory=live_factory))
    if len(a) >= 4 and a[0] == 'sim':
        sys.exit(sim(a[1], int(a[2]), a[3]))
    if len(a) >= 2 and a[0] == 'tones':
        sys.exit(write_tones(a[1]))
    if len(a) >= 2 and a[0] == 'endian':
        print(guess_endian(open(a[1], 'rb').read(2 * 1024 * 1024)))
        sys.exit(0)
    sys.stderr.write(__doc__)
    sys.exit(2)
