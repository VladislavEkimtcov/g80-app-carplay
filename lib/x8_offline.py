# -*- coding: utf-8 -*-
"""Excursion 8 report reader, for the Mac (Python 3; the functions also run on 2.6).

    python3 tools/excursion8/x8_offline.py <report-dir>

  - decodes every saved RTSP request/response and event message (binary plists, TLVs) into
    <report-dir>/decoded.txt
  - decrypts each captured screen stream with the keys the car logged (keys.txt) and writes
    <report-dir>/streams/<label>.h264 (Annex-B), plus PNG pictures of the first frames when ffmpeg
    is installed (brew install ffmpeg)
Screen stream format (from lvalen91/carplayd): 128-byte header (body size u32 LE, opcode at byte 4),
then the body. Opcode 1 = video config (avcC, plaintext); opcode 0 = video frame, ChaCha20-Poly1305
with the stream's output key, nonce = 4 zero bytes + frame counter (LE), AAD = the 128-byte header.
"""
import glob
import os
import re
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cp_crypto as C  # noqa: E402
import bplist as BP  # noqa: E402


def decrypt_screen(data, key):
    """[(opcode, plaintext or None)] for every complete frame."""
    data = bytearray(data)
    out, i, ctr = [], 0, 0
    decrypt_screen.hevc = False
    while i + 128 <= len(data):
        hdr = data[i:i + 128]
        size = struct.unpack('<I', C.B(hdr[:4]))[0]
        if i + 128 + size > len(data):
            break
        body = data[i + 128:i + 128 + size]
        op = hdr[4]
        if op == 1 and hdr[6] & 0x08:
            decrypt_screen.hevc = True
        if op == 0 and size >= 16:
            pt = C.aead_decrypt(key, C.nonce_counter(ctr), body, hdr)
            ctr += 1
            out.append((op, pt))
        else:
            out.append((op, body))
        i += 128 + size
    return out


def avcc_config_to_annexb(cfg):
    cfg = bytearray(cfg)
    if len(cfg) < 7 or cfg[0] != 1:
        return bytearray(), 4
    nal_len = (cfg[4] & 3) + 1
    out = bytearray()
    i = 5
    for kind in ('sps', 'pps'):
        if i >= len(cfg):
            break
        n = cfg[i] & (0x1f if kind == 'sps' else 0xff)
        i += 1
        for _ in range(n):
            ln = (cfg[i] << 8) | cfg[i + 1]
            out += bytearray(b'\x00\x00\x00\x01') + cfg[i + 2:i + 2 + ln]
            i += 2 + ln
    return out, nal_len


def hvcc_config_to_annexb(cfg):
    """HEVC config: an hvcC record (possibly inside an hvc1 sample entry) -> VPS/SPS/PPS Annex-B."""
    cfg = bytearray(cfg)
    at = bytes(cfg).find(b'hvcC')
    rec = cfg[at + 4:] if at >= 0 else cfg
    if len(rec) < 23:
        return bytearray(), 4
    nal_len = (rec[21] & 3) + 1
    out, i = bytearray(), 23
    for _ in range(rec[22]):
        i += 1                                           # array type
        n = (rec[i] << 8) | rec[i + 1]
        i += 2
        for _ in range(n):
            ln = (rec[i] << 8) | rec[i + 1]
            out += bytearray(b'\x00\x00\x00\x01') + rec[i + 2:i + 2 + ln]
            i += 2 + ln
    return out, nal_len


def avcc_to_annexb(frame, nal_len):
    frame = bytearray(frame)
    out, i = bytearray(), 0
    while i + nal_len <= len(frame):
        ln = 0
        for b in frame[i:i + nal_len]:
            ln = (ln << 8) | b
        out += bytearray(b'\x00\x00\x00\x01') + frame[i + nal_len:i + nal_len + ln]
        i += nal_len + ln
    return out


def decode_report(rep):
    lines = []
    for f in sorted(glob.glob(os.path.join(rep, 'rtsp', '*.bin'))):
        raw = bytearray(open(f, 'rb').read())
        lines.append('=== %s (%d bytes)' % (os.path.basename(f), len(raw)))
        head_end = bytes(raw).find(b'\r\n\r\n')
        first_end = bytes(raw).find(b'\r\n')
        body = raw[head_end + 4:] if head_end >= 0 else raw[first_end + 2:]
        lines.append(bytes(raw[:max(first_end, 0)]).decode('latin-1'))
        if body[:8] == bytearray(b'bplist00'):
            try:
                lines.append(BP.describe(BP.loads(body), 1, 20000))
            except Exception as e:
                lines.append('  plist error %r' % (e,))
        elif body and 'pair' in f:
            lines.append('  TLV ' + C.tlv_describe(C.tlv_decode(body)))
        elif body:
            lines.append('  %r' % bytes(body[:200]))
    out = os.path.join(rep, 'decoded.txt')
    open(out, 'w').write('\n'.join(lines) + '\n')
    print('wrote %s' % out)


def decode_screens(rep):
    keys = {}
    if os.path.exists(os.path.join(rep, 'keys.txt')):
        for line in open(os.path.join(rep, 'keys.txt')):
            m = re.match(r'(\S+) type 110 scid \d+ output_key ([0-9a-f]+)', line)
            if m:
                keys['screen_' + m.group(1)] = bytearray(bytes.fromhex(m.group(2)) if hasattr(bytes, 'fromhex')
                                                         else m.group(2).decode('hex'))
    for f in sorted(glob.glob(os.path.join(rep, 'streams', 'screen_*.bin'))):
        label = os.path.basename(f)[:-4]
        key = keys.get(label)
        data = open(f, 'rb').read()
        if key is None:
            print('%s: no key in keys.txt' % label)
            continue
        frames = decrypt_screen(data, key)
        bad = sum(1 for op, pt in frames if pt is None)
        annexb, nal_len = bytearray(), 4
        for op, pt in frames:
            if op == 1:
                conv = hvcc_config_to_annexb if decrypt_screen.hevc else avcc_config_to_annexb
                cfg, nal_len = conv(pt)
                annexb += cfg
            elif op == 0 and pt is not None:
                annexb += avcc_to_annexb(pt, nal_len)
        h264 = os.path.join(rep, 'streams', label + ('.h265' if decrypt_screen.hevc else '.h264'))
        open(h264, 'wb').write(bytes(annexb))
        ops = {}
        for op, _pt in frames:
            ops[op] = ops.get(op, 0) + 1
        print('%s: %d frames %r, %d failed to decrypt -> %s (%d bytes)' % (label, len(frames), ops, bad, h264, len(annexb)))
        if annexb:
            try:
                subprocess.call(['ffmpeg', '-loglevel', 'error', '-y', '-i', h264, '-frames:v', '5',
                                 os.path.join(rep, 'streams', label + '_%02d.png')])
                print('  pictures: %s_*.png' % os.path.join(rep, 'streams', label))
            except OSError:
                print('  (install ffmpeg for pictures)')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.stderr.write(__doc__)
        sys.exit(2)
    decode_report(sys.argv[1])
    decode_screens(sys.argv[1])
