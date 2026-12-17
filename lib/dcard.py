# -*- coding: utf-8 -*-
"""Decode test card helper (runs on the head unit's Python 2.6.4; the functions also run on
Python 3 for the host tests).

    dcard.py now                                   wall clock, seconds
    dcard.py cpu "<cpu line before>" "<after>"     busy % between two /proc/stat 'cpu' lines
    dcard.py bench <stream.bin> <keyhex> <lib.so|-> <ref.h264> <pysecs> <out.h264>
                     pure-Python decrypt rate for <pysecs>, then the native library on every frame;
                     checks the native Annex-B against <ref.h264>; prints RESULT lines
    dcard.py feed <stream.bin> <keyhex> <lib.so> <fps> <loops> <log>
                     the live CarPlay shape: decrypt each screen frame with the native library
                     (or pure Python when <lib.so> is '-'),
                     turn it into Annex-B and write it to stdout at <fps> (blocking writes =
                     the decoder's back-pressure). Timing goes to <log>

Screen stream format (docs/13 17.3, from lvalen91/carplayd): 128-byte header (body size u32 LE,
opcode at byte 4), then the body. Opcode 1 = avcC config (plaintext); opcode 0 = one video frame,
ChaCha20-Poly1305 with the stream's output key, nonce = 4 zero bytes + frame counter (u64 LE),
AAD = the 128-byte header.
"""
import binascii
import ctypes
import hashlib
import os
import struct
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)


def _b(x):
    return bytes(x) if not isinstance(x, bytes) else x


def nonce_counter(n):
    return b'\x00' * 4 + struct.pack('<Q', n)


class Native(object):
    """libcpchacha.so through ctypes."""

    def __init__(self, path):
        self.lib = ctypes.CDLL(path)
        self.lib.cp_aead_decrypt.restype = ctypes.c_int
        if self.lib.cp_version() != 1:
            raise RuntimeError('cp_version mismatch')

    def decrypt(self, key, nonce, ct_tag, aad=b''):
        ct_tag = _b(ct_tag)
        n = len(ct_tag) - 16
        if n < 0:
            return None
        out = ctypes.create_string_buffer(max(n, 1))
        rc = self.lib.cp_aead_decrypt(_b(key), _b(nonce), _b(aad), ctypes.c_uint32(len(aad)),
                                      ct_tag, ctypes.c_uint32(n), out)
        return out.raw[:n] if rc == 0 else None

    def encrypt(self, key, nonce, pt, aad=b''):
        """ciphertext + 16-byte tag (cp_aead_encrypt; libraries built before it lack the symbol)."""
        pt = _b(pt)
        out = ctypes.create_string_buffer(len(pt) + 16)
        self.lib.cp_aead_encrypt(_b(key), _b(nonce), _b(aad), ctypes.c_uint32(len(aad)),
                                 pt, ctypes.c_uint32(len(pt)), out)
        return out.raw


def python_decrypt(key, nonce, ct_tag, aad=b''):
    import cp_crypto as C
    pt = C.aead_decrypt(key, nonce, ct_tag, aad)
    return None if pt is None else _b(pt)


def read_stream_key(keys_txt, label):
    for line in open(keys_txt):
        parts = line.split()
        if parts and parts[0] == label and 'output_key' in parts:
            return parts[parts.index('output_key') + 1]
    raise KeyError(label)


def frames(data):
    """[(header, opcode, body)] for every complete frame."""
    out, i = [], 0
    while i + 128 <= len(data):
        hdr = data[i:i + 128]
        size = struct.unpack('<I', hdr[:4])[0]
        if i + 128 + size > len(data):
            break
        out.append((hdr, bytearray(hdr[4:5])[0], data[i + 128:i + 128 + size]))
        i += 128 + size
    return out


def avcc_config_to_annexb(cfg):
    cfg = bytearray(cfg)
    if len(cfg) < 7 or cfg[0] != 1:
        return b'', 4
    nal_len = (cfg[4] & 3) + 1
    out = bytearray()
    i = 5
    for _kind in ('sps', 'pps'):
        if i >= len(cfg):
            break
        count = cfg[i] & (0x1f if _kind == 'sps' else 0xff)
        i += 1
        for _ in range(count):
            ln = (cfg[i] << 8) | cfg[i + 1]
            out += b'\x00\x00\x00\x01' + cfg[i + 2:i + 2 + ln]
            i += 2 + ln
    return bytes(out), nal_len


def avcc_to_annexb(frame, nal_len):
    frame = bytearray(frame)
    out, i = bytearray(), 0
    while i + nal_len <= len(frame):
        ln = 0
        for b in frame[i:i + nal_len]:
            ln = (ln << 8) | b
        out += b'\x00\x00\x00\x01' + frame[i + nal_len:i + nal_len + ln]
        i += nal_len + ln
    return bytes(out)


def decrypt_to_annexb(data, key, decrypt, limit_secs=None):
    """Annex-B of the whole capture and stats {frames, bad, bytes, secs}. With limit_secs, stops
    after that much decrypt time (for the slow pure-Python rate)."""
    out = []
    nal_len = 4
    ctr = 0
    st = {'frames': 0, 'bad': 0, 'bytes': 0, 'secs': 0.0, 'stopped': False}
    for hdr, op, body in frames(data):
        if op == 1:
            cfg, nal_len = avcc_config_to_annexb(body)
            out.append(cfg)
        elif op == 0 and len(body) >= 16:
            t = time.time()
            pt = decrypt(key, nonce_counter(ctr), body, hdr)
            st['secs'] += time.time() - t
            ctr += 1
            st['frames'] += 1
            st['bytes'] += len(body)
            if pt is None:
                st['bad'] += 1
            else:
                out.append(avcc_to_annexb(pt, nal_len))
            if limit_secs is not None and st['secs'] >= limit_secs:
                st['stopped'] = True
                break
    return b''.join(out), st


def cmd_bench(binf, keyhex, libpath, ref, pysecs, outf):
    data = open(binf, 'rb').read()
    key = binascii.unhexlify(keyhex.strip())   # bytearray.fromhex needs unicode on 2.6
    _, st = decrypt_to_annexb(data, key, python_decrypt, float(pysecs))
    rate = st['bytes'] / st['secs'] / 1024.0 if st['secs'] else 0
    print('RESULT python_decrypt frames=%d bad=%d kib=%.0f secs=%.2f rate_kib_s=%.1f fps=%.2f'
          % (st['frames'], st['bad'], st['bytes'] / 1024.0, st['secs'], rate,
             st['frames'] / st['secs'] if st['secs'] else 0))
    sys.stdout.flush()
    if libpath == '-':
        print('RESULT native_decrypt=SKIPPED (no library)')
        return 0
    try:
        nat = Native(libpath)
    except Exception as e:
        print('RESULT native_decrypt=LOAD_FAILED %r' % (e,))
        return 1
    annexb, st = decrypt_to_annexb(data, key, nat.decrypt)
    rate = st['bytes'] / st['secs'] / 1024.0 if st['secs'] else 0
    refd = open(ref, 'rb').read()
    same = hashlib.md5(annexb).hexdigest() == hashlib.md5(refd).hexdigest()
    open(outf, 'wb').write(annexb)
    print('RESULT native_decrypt frames=%d bad=%d kib=%.0f secs=%.3f rate_kib_s=%.0f fps=%.0f '
          'annexb_matches_reference=%s'
          % (st['frames'], st['bad'], st['bytes'] / 1024.0, st['secs'], rate,
             st['frames'] / st['secs'] if st['secs'] else 0, same))
    return 0 if (same and not st['bad']) else 1


def cmd_feed(binf, keyhex, libpath, fps, loops, logf):
    data = open(binf, 'rb').read()
    key = binascii.unhexlify(keyhex.strip())
    decrypt = python_decrypt if libpath == '-' else Native(libpath).decrypt
    fl = frames(data)
    log = open(logf, 'a')
    period = 1.0 / float(fps)
    out = sys.stdout
    out = getattr(out, 'buffer', out)
    n = late = 0
    dec_t = write_t = 0.0
    dec_max = write_max = 0.0
    t0 = time.time()
    deadline = t0
    try:
        for loop in range(int(loops)):
            ctr = 0
            nal_len = 4
            for hdr, op, body in fl:
                if op == 1:
                    cfg, nal_len = avcc_config_to_annexb(body)
                    out.write(cfg)
                    continue
                if op != 0 or len(body) < 16:
                    continue
                t = time.time()
                pt = decrypt(key, nonce_counter(ctr), body, hdr)
                d = time.time() - t
                dec_t += d
                dec_max = max(dec_max, d)
                ctr += 1
                if pt is None:
                    log.write('frame %d: tag mismatch\n' % n)
                    continue
                unit = avcc_to_annexb(pt, nal_len)
                now = time.time()
                if now < deadline:
                    time.sleep(deadline - now)
                elif now - deadline > period:
                    late += 1
                t = time.time()
                out.write(unit)
                out.flush()
                w = time.time() - t
                write_t += w
                write_max = max(write_max, w)
                n += 1
                deadline += period
    except IOError as e:          # the decoder went away (pipe closed)
        log.write('pipe closed after %d frames: %r\n' % (n, e))
    wall = time.time() - t0
    log.write('RESULT feed frames=%d wall=%.2f achieved_fps=%.2f target_fps=%s late_frames=%d '
              'decrypt_ms_avg=%.2f decrypt_ms_max=%.2f write_ms_avg=%.2f write_ms_max=%.2f\n'
              % (n, wall, n / wall if wall else 0, fps, late, 1000 * dec_t / max(n, 1),
                 1000 * dec_max, 1000 * write_t / max(n, 1), 1000 * write_max))
    log.close()
    return 0


def cmd_cpu(a, b):
    def parse(line):
        v = [int(x) for x in line.split()[1:]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return sum(v), idle
    ta, ia = parse(a)
    tb, ib = parse(b)
    dt = tb - ta
    print('%.0f' % (100.0 * (dt - (ib - ia)) / dt if dt > 0 else 0))
    return 0


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    c = argv[0]
    if c == 'now':
        print('%.3f' % time.time())
        return 0
    if c == 'cpu':
        return cmd_cpu(argv[1], argv[2])
    if c == 'bench':
        return cmd_bench(*argv[1:7])
    if c == 'feed':
        return cmd_feed(*argv[1:7])
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
