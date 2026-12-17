# -*- coding: utf-8 -*-
"""Binary property lists (bplist00), reader and writer, for Python 2.6 and 3.x.

Types: dict, list/tuple, str/unicode, int (incl. unsigned 64-bit), bool, float, Data (raw bytes),
None (written as an empty string is NOT done: None is skipped in dicts). Data comes back as Data
(a bytearray subclass) so it can be told apart from text on Python 2.
"""
import struct
import sys

PY3 = sys.version_info[0] >= 3
if PY3:
    text_type = str
    int_types = (int,)
else:
    text_type = unicode  # noqa: F821
    int_types = (int, long)  # noqa: F821


class Data(bytearray):
    def __repr__(self):
        return 'Data(%d:%s%s)' % (len(self), ''.join(['%02x' % b for b in self[:24]]), '..' if len(self) > 24 else '')


# ------------------------------------------------------------------ reader
def loads(data):
    data = bytearray(data)
    if data[:8] != bytearray(b'bplist00'):
        raise ValueError('not a binary plist')
    off_size, ref_size = data[-26], data[-25]
    num, top, table = [_uint(data[-24 + 8 * i:-16 + 8 * i if i < 2 else None]) for i in range(3)]
    offsets = [_uint(data[table + i * off_size:table + (i + 1) * off_size]) for i in range(num)]
    cache = {}

    def obj(ref, depth=0):
        if depth > 64:
            raise ValueError('nesting too deep')
        if ref in cache:
            return cache[ref]
        o = offsets[ref]
        m = data[o]
        hi, lo = m >> 4, m & 0x0f

        def length():
            if lo != 0x0f:
                return lo, o + 1
            n = 1 << (data[o + 1] & 0x0f)
            return _uint(data[o + 2:o + 2 + n]), o + 2 + n
        if m == 0x00:
            v = None
        elif m == 0x08:
            v = False
        elif m == 0x09:
            v = True
        elif hi == 0x1:
            n = 1 << lo
            raw = data[o + 1:o + 1 + n]
            if n == 16:
                v = _uint(raw[8:])                       # 128-bit: unsigned 64-bit value in the low half
            elif n == 8:
                v = struct.unpack('>q', bytes(raw))[0]
            else:
                v = _uint(raw)
        elif hi == 0x2:
            n = 1 << lo
            v = struct.unpack('>f' if n == 4 else '>d', bytes(data[o + 1:o + 1 + n]))[0]
        elif hi == 0x3:
            v = ('date', struct.unpack('>d', bytes(data[o + 1:o + 9]))[0])
        elif hi == 0x4:
            n, s = length()
            v = Data(data[s:s + n])
        elif hi == 0x5:
            n, s = length()
            v = bytes(data[s:s + n]).decode('ascii', 'replace')
        elif hi == 0x6:
            n, s = length()
            v = bytes(data[s:s + 2 * n]).decode('utf-16-be', 'replace')
        elif hi == 0x8:
            v = ('uid', _uint(data[o + 1:o + 2 + lo]))
        elif hi == 0xA:
            n, s = length()
            v = [obj(_uint(data[s + i * ref_size:s + (i + 1) * ref_size]), depth + 1) for i in range(n)]
        elif hi == 0xD:
            n, s = length()
            keys = [obj(_uint(data[s + i * ref_size:s + (i + 1) * ref_size]), depth + 1) for i in range(n)]
            s2 = s + n * ref_size
            vals = [obj(_uint(data[s2 + i * ref_size:s2 + (i + 1) * ref_size]), depth + 1) for i in range(n)]
            v = dict(zip(keys, vals))
        else:
            v = ('unknown_type_0x%02x' % m)
        cache[ref] = v
        return v
    return obj(top)


def _uint(b):
    v = 0
    for x in bytearray(b):
        v = (v << 8) | x
    return v


# ------------------------------------------------------------------ writer
def dumps(value):
    objs = []

    def add(v):
        idx = len(objs)
        objs.append(None)
        if isinstance(v, dict):
            keys = sorted(v.keys())
            krefs = [add(k) for k in keys]
            vrefs = [add(v[k]) for k in keys]
            objs[idx] = ('dict', krefs, vrefs)
        elif isinstance(v, (list, tuple)):
            objs[idx] = ('array', [add(x) for x in v])
        else:
            objs[idx] = ('leaf', _leaf(v))
        return idx
    add(value)
    n = len(objs)
    ref_size = 1 if n < 256 else 2 if n < 65536 else 4
    body = bytearray(b'bplist00')
    offsets = []
    for o in objs:
        offsets.append(len(body))
        if o[0] == 'leaf':
            body += o[1]
        elif o[0] == 'array':
            body += _marker(0xA, len(o[1])) + _refs(o[1], ref_size)
        else:
            body += _marker(0xD, len(o[1])) + _refs(o[1], ref_size) + _refs(o[2], ref_size)
    table = len(body)
    off_size = 1 if table < 256 else 2 if table < 65536 else 4
    for off in offsets:
        body += _uint_bytes(off, off_size)
    body += bytearray(6) + bytearray([off_size, ref_size])
    body += bytearray(struct.pack('>QQQ', n, 0, table))
    return bytes(body)


def _refs(refs, size):
    out = bytearray()
    for r in refs:
        out += _uint_bytes(r, size)
    return out


def _uint_bytes(v, size):
    return bytearray(struct.pack({1: '>B', 2: '>H', 4: '>I', 8: '>Q'}[size], v))


def _marker(kind, n):
    if n < 15:
        return bytearray([(kind << 4) | n])
    return bytearray([(kind << 4) | 0x0f]) + _int_obj(n)


def _int_obj(v):
    if 0 <= v < 1 << 8:
        return bytearray([0x10, v])
    if 0 <= v < 1 << 16:
        return bytearray([0x11]) + bytearray(struct.pack('>H', v))
    if 0 <= v < 1 << 32:
        return bytearray([0x12]) + bytearray(struct.pack('>I', v))
    if -(1 << 63) <= v < (1 << 63):
        return bytearray([0x13]) + bytearray(struct.pack('>q', v))
    return bytearray([0x14]) + bytearray(8) + bytearray(struct.pack('>Q', v & ((1 << 64) - 1)))


def _leaf(v):
    if v is None:
        return bytearray([0x00])
    if v is True:
        return bytearray([0x09])
    if v is False:
        return bytearray([0x08])
    if isinstance(v, Data) or (PY3 and isinstance(v, (bytes, bytearray))) or (
            not PY3 and isinstance(v, bytearray)):
        return _marker(0x4, len(v)) + bytearray(v)
    if isinstance(v, int_types):
        return _int_obj(v)
    if isinstance(v, float):
        return bytearray([0x23]) + bytearray(struct.pack('>d', v))
    if not PY3 and isinstance(v, str):
        v = v.decode('utf-8')
    if isinstance(v, text_type):
        try:
            raw = v.encode('ascii')
            return _marker(0x5, len(raw)) + bytearray(raw)
        except UnicodeError:
            raw = v.encode('utf-16-be')
            return _marker(0x6, len(raw) // 2) + bytearray(raw)
    raise TypeError('cannot write %r' % (type(v),))


def describe(v, indent=0, limit=4000):
    """Readable text for the logs."""
    out = []

    def walk(x, ind):
        pad = '  ' * ind
        if isinstance(x, dict):
            for k in sorted(x.keys(), key=lambda s: '%s' % (s,)):
                if isinstance(x[k], (dict, list)):
                    out.append('%s%s:' % (pad, k))
                    walk(x[k], ind + 1)
                else:
                    out.append('%s%s: %r' % (pad, k, x[k]))
        elif isinstance(x, list):
            for i, e in enumerate(x):
                out.append('%s- [%d]' % (pad, i))
                walk(e, ind + 1)
        else:
            out.append('%s%r' % (pad, x))
    walk(v, indent)
    s = '\n'.join(out)
    return s if len(s) <= limit else s[:limit] + '\n...(%d more chars)' % (len(s) - limit)


def selftest():
    ok = True
    sample = {'type': 110, 'streams': [{'type': 110, 'streamConnectionID': (1 << 64) - 5, 'x': -3},
                                       {'type': 100, 'audioFormat': 0x8000, 'input': True}],
              'name': u'User’s iPhone', 'data': Data(b'\x00\x01\x02' * 40), 'f': 1.5,
              'big': 0x0000006144440B80, 'empty': [], 'ok': False, 'long': 'x' * 300}
    back = loads(dumps(sample))
    if back != sample:
        print('FAIL bplist roundtrip:\n%r\n%r' % (back, sample))
        ok = False
    try:
        import plistlib
        if hasattr(plistlib, 'loads') and hasattr(plistlib, 'FMT_BINARY'):
            pl = dict(sample)
            pl['data'] = bytes(sample['data'])
            pl['streams'] = [dict(s) for s in sample['streams']]
            pl['streams'][0]['streamConnectionID'] = (1 << 63) - 5      # plistlib writes signed only
            theirs = plistlib.dumps(pl, fmt=plistlib.FMT_BINARY)
            mine_read = loads(theirs)
            if mine_read['streams'][0]['streamConnectionID'] != (1 << 63) - 5 or mine_read['name'] != pl['name']:
                print('FAIL reading plistlib output')
                ok = False
            pl2 = dict(sample)
            pl2['streams'] = [dict(s) for s in sample['streams']]
            pl2['streams'][0]['streamConnectionID'] = 12345
            theirs_read = plistlib.loads(dumps(pl2))
            if theirs_read['big'] != sample['big'] or theirs_read['data'] != bytes(sample['data']) \
                    or theirs_read['streams'][1]['audioFormat'] != 0x8000:
                print('FAIL plistlib reading ours')
                ok = False
    except ImportError:
        pass
    print('bplist SELFTEST %s' % ('PASS' if ok else 'FAIL'))
    return ok


if __name__ == '__main__':
    sys.exit(0 if selftest() else 1)
