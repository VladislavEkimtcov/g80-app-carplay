# -*- coding: utf-8 -*-
"""Pure-Python crypto for the CarPlay receiver handshake on the head unit (Python 2.6; also 3.x).

The head unit's Python has hashlib (SHA-1, SHA-512) and hmac, nothing else. This module adds what
the AirPlay/CarPlay pairing needs, written from the public specifications:

  HKDF-SHA512 (RFC 5869)          ChaCha20-Poly1305 AEAD (RFC 8439)
  X25519 (RFC 7748)               Ed25519 (RFC 8032)
  AES-128 + CTR (FIPS-197)        SRP-6a server, 3072-bit group, SHA-512 (RFC 5054 group,
  TLV8 (HomeKit pairing TLVs)     HomeKit conventions as used by the iPhone)

Speed matters only for short messages; none of this is used for video. Values are bytearrays.
Checked against the RFC vectors in selftest() and, on a development machine, against the
`cryptography` / PyNaCl packages (tools/excursion8/test_against_libs.py).
"""
import binascii
import hashlib
import hmac
import os
import struct


def B(x):
    """bytes for the standard library (str on Python 2)."""
    return bytes(bytearray(x))


def le_int(b):
    b = bytearray(b)
    b.reverse()
    return int(binascii.hexlify(B(b)) or b'0', 16)


def be_int(b):
    return int(binascii.hexlify(B(b)) or b'0', 16)


def int_be(n, length):
    h = '%x' % n
    h = ('0' * (length * 2 - len(h))) + h
    return bytearray(binascii.unhexlify(h.encode('ascii')))


def int_le(n, length):
    b = int_be(n, length)
    b.reverse()
    return b


def rand(n):
    return bytearray(os.urandom(n))


# ------------------------------------------------------------------ hashes, HKDF
def sha512(*parts):
    h = hashlib.sha512()
    for p in parts:
        h.update(B(p))
    return bytearray(h.digest())


def sha1(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update(B(p))
    return bytearray(h.digest())


def hmac_sha512(key, msg):
    return bytearray(hmac.new(B(key), B(msg), hashlib.sha512).digest())


def hkdf_sha512(ikm, salt, info, length=32):
    prk = hmac_sha512(salt, ikm)
    out, t, i = bytearray(), bytearray(), 1
    while len(out) < length:
        t = hmac_sha512(prk, t + bytearray(info) + bytearray([i]))
        out += t
        i += 1
    return out[:length]


# ------------------------------------------------------------------ ChaCha20-Poly1305 (RFC 8439)
_M32 = 0xffffffff


def _chacha_block(key_words, counter, nonce_words):
    s = [0x61707865, 0x3320646e, 0x79622d32, 0x6b206574] + key_words + [counter & _M32] + nonce_words
    x = list(s)

    def qr(a, b, c, d):
        xa, xb, xc, xd = x[a], x[b], x[c], x[d]
        xa = (xa + xb) & _M32; xd ^= xa; xd = ((xd << 16) & _M32) | (xd >> 16)
        xc = (xc + xd) & _M32; xb ^= xc; xb = ((xb << 12) & _M32) | (xb >> 20)
        xa = (xa + xb) & _M32; xd ^= xa; xd = ((xd << 8) & _M32) | (xd >> 24)
        xc = (xc + xd) & _M32; xb ^= xc; xb = ((xb << 7) & _M32) | (xb >> 25)
        x[a], x[b], x[c], x[d] = xa, xb, xc, xd
    for _ in range(10):
        qr(0, 4, 8, 12); qr(1, 5, 9, 13); qr(2, 6, 10, 14); qr(3, 7, 11, 15)
        qr(0, 5, 10, 15); qr(1, 6, 11, 12); qr(2, 7, 8, 13); qr(3, 4, 9, 14)
    return bytearray(struct.pack('<16I', *[(x[i] + s[i]) & _M32 for i in range(16)]))


def chacha20_xor(key, counter, nonce, data):
    kw = list(struct.unpack('<8I', B(key)))
    nw = list(struct.unpack('<3I', B(nonce)))
    data = bytearray(data)
    out = bytearray(len(data))
    for off in range(0, len(data), 64):
        ks = _chacha_block(kw, counter, nw)
        counter += 1
        chunk = data[off:off + 64]
        for i in range(len(chunk)):
            out[off + i] = chunk[i] ^ ks[i]
    return out


def poly1305(key, msg):
    r = le_int(key[:16]) & 0x0ffffffc0ffffffc0ffffffc0fffffff
    s = le_int(key[16:32])
    p = (1 << 130) - 5
    acc = 0
    msg = bytearray(msg)
    for i in range(0, len(msg), 16):
        acc = ((acc + le_int(msg[i:i + 16] + bytearray([1]))) * r) % p
    return int_le((acc + s) & ((1 << 128) - 1), 16)


def _pad16(n):
    return bytearray((16 - n % 16) % 16)


def _aead_tag(key, nonce, aad, ct):
    otk = chacha20_xor(key, 0, nonce, bytearray(32))
    mac = (bytearray(aad) + _pad16(len(aad)) + ct + _pad16(len(ct)) +
           bytearray(struct.pack('<QQ', len(aad), len(ct))))
    return poly1305(otk, mac)


def aead_encrypt(key, nonce, plaintext, aad=b''):
    """Returns ciphertext + 16-byte tag."""
    ct = chacha20_xor(key, 1, nonce, plaintext)
    return ct + _aead_tag(key, nonce, aad, ct)


def aead_decrypt(key, nonce, ct_tag, aad=b''):
    """Returns the plaintext, or None if the tag does not match."""
    ct_tag = bytearray(ct_tag)
    if len(ct_tag) < 16:
        return None
    ct, tag = ct_tag[:-16], ct_tag[-16:]
    want = _aead_tag(key, nonce, aad, ct)
    diff = 0
    for i in range(16):
        diff |= want[i] ^ tag[i]
    if diff:
        return None
    return chacha20_xor(key, 1, nonce, ct)


def nonce8(label):
    """HomeKit pairing nonce: 4 zero bytes + 8-byte label such as b'PS-Msg05'."""
    return bytearray(4) + bytearray(label)


def nonce_counter(n):
    """Control-channel / stream nonce: 4 zero bytes + 64-bit little-endian counter."""
    return bytearray(4) + bytearray(struct.pack('<Q', n))


# ------------------------------------------------------------------ X25519 (RFC 7748)
_P = 2 ** 255 - 19


def x25519(k, u):
    k = bytearray(k)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    k = le_int(k)
    x1 = le_int(u) & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in range(254, -1, -1):
        kt = (k >> t) & 1
        swap ^= kt
        if swap:
            x2, x3 = x3, x2
            z2, z3 = z3, z2
        swap = kt
        a = (x2 + z2) % _P
        aa = a * a % _P
        b = (x2 - z2) % _P
        bb = b * b % _P
        e = (aa - bb) % _P
        c = (x3 + z3) % _P
        d = (x3 - z3) % _P
        da = d * a % _P
        cb = c * b % _P
        x3 = (da + cb) * (da + cb) % _P
        z3 = x1 * (da - cb) * (da - cb) % _P
        x2 = aa * bb % _P
        z2 = e * (aa + 121665 * e) % _P
    if swap:
        x2, x3 = x3, x2
        z2, z3 = z3, z2
    return int_le(x2 * pow(z2, _P - 2, _P) % _P, 32)


def x25519_base(k):
    return x25519(k, int_le(9, 32))


# ------------------------------------------------------------------ Ed25519 (RFC 8032)
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _recover_x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * pow(5, _P - 2, _P) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % _P
    b = (p[1] + p[0]) * (q[1] + q[0]) % _P
    c = 2 * p[3] * q[3] * _D % _P
    d = 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s, p):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _encode(p):
    zi = pow(p[2], _P - 2, _P)
    x, y = p[0] * zi % _P, p[1] * zi % _P
    return int_le(y | ((x & 1) << 255), 32)


def _decode(s):
    s = le_int(s)
    y = s & ((1 << 255) - 1)
    x = _recover_x(y, s >> 255)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _clamp(h):
    a = le_int(h[:32])
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a


def ed25519_public(seed):
    return _encode(_mul(_clamp(sha512(seed)), _G))


def ed25519_sign(seed, msg, public=None):
    h = sha512(seed)
    a = _clamp(h)
    pub = public or _encode(_mul(a, _G))
    r = le_int(sha512(h[32:], msg)) % _L
    rp = _encode(_mul(r, _G))
    k = le_int(sha512(rp, pub, msg)) % _L
    return rp + int_le((r + k * a) % _L, 32)


def ed25519_verify(public, msg, sig):
    sig = bytearray(sig)
    if len(sig) != 64 or len(public) != 32:
        return False
    a = _decode(public)
    r = _decode(sig[:32])
    s = le_int(sig[32:])
    if a is None or r is None or s >= _L:
        return False
    k = le_int(sha512(sig[:32], public, msg)) % _L
    return _encode(_mul(s, _G)) == _encode(_add(r, _mul(k, a)))


# ------------------------------------------------------------------ AES-128 (encryption only) + CTR
def _xtime(a):
    a <<= 1
    return (a ^ 0x1b) & 0xff if a & 0x100 else a


def _gmul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def _make_sbox():
    sbox = [0] * 256
    for i in range(256):
        inv = 0
        if i:
            for j in range(1, 256):
                if _gmul(i, j) == 1:
                    inv = j
                    break
        s = inv
        for k in range(1, 5):
            s ^= ((inv << k) | (inv >> (8 - k))) & 0xff
        sbox[i] = s ^ 0x63
    return sbox


_SBOX = None


def _expand_key(key):
    global _SBOX
    if _SBOX is None:
        _SBOX = _make_sbox()
    w = list(bytearray(key))
    rcon = 1
    while len(w) < 176:
        t = w[-4:]
        if len(w) % 16 == 0:
            t = [_SBOX[t[1]] ^ rcon, _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]]
            rcon = _xtime(rcon)
        w += [w[len(w) - 16 + i] ^ t[i] for i in range(4)]
    return [w[16 * r:16 * r + 16] for r in range(11)]


def aes128_encrypt_block(round_keys, block):
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 11):
        s = [_SBOX[v] for v in s]
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]           # ShiftRows (column-major)
        if rnd != 10:
            m = []
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                m += [_gmul(a[0], 2) ^ _gmul(a[1], 3) ^ a[2] ^ a[3],
                      a[0] ^ _gmul(a[1], 2) ^ _gmul(a[2], 3) ^ a[3],
                      a[0] ^ a[1] ^ _gmul(a[2], 2) ^ _gmul(a[3], 3),
                      _gmul(a[0], 3) ^ a[1] ^ a[2] ^ _gmul(a[3], 2)]
            s = m
        s = [s[i] ^ round_keys[rnd][i] for i in range(16)]
    return bytearray(s)


class AesCtr(object):
    """AES-128 in CTR mode, 128-bit big-endian counter; the keystream continues across calls."""

    def __init__(self, key, iv):
        self.rk = _expand_key(key)
        self.ctr = be_int(iv)
        self.buf = bytearray()

    def crypt(self, data):
        data = bytearray(data)
        while len(self.buf) < len(data):
            self.buf += aes128_encrypt_block(self.rk, int_be(self.ctr, 16))
            self.ctr = (self.ctr + 1) & ((1 << 128) - 1)
        out = bytearray([data[i] ^ self.buf[i] for i in range(len(data))])
        self.buf = self.buf[len(data):]
        return out


# ------------------------------------------------------------------ SRP-6a (pair-setup)
N3072 = int(
    'FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74'
    '020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437'
    '4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED'
    'EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05'
    '98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB'
    '9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B'
    'E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718'
    '3995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33'
    'A85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7'
    'ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864'
    'D87602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E2'
    '08E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF', 16)
G5 = 5
NLEN = 384


def _pad(n):
    return int_be(n, NLEN)


class SrpServer(object):
    """Accessory side. Conventions as the iPhone uses them (HomeKit): k = H(N | PAD(g)),
    x = H(s | H(I ":" P)), u = H(PAD(A) | PAD(B)), K = H(PAD(S)),
    M1 = H(H(N) xor H(g) | H(I) | s | PAD(A) | PAD(B) | K) with H(g) over the single byte 5,
    M2 = H(PAD(A) | M1 | K)."""

    def __init__(self, username, password, salt=None, b=None):
        self.I = bytearray(username)
        self.salt = bytearray(salt) if salt is not None else rand(16)
        self.b = be_int(b if b is not None else rand(32))
        k = be_int(sha512(_pad(N3072), _pad(G5)))
        x = be_int(sha512(self.salt, sha512(self.I, b':', bytearray(password))))
        self.v = pow(G5, x, N3072)
        self.B = (k * self.v + pow(G5, self.b, N3072)) % N3072
        self.K = None

    def public(self):
        return _pad(self.B)

    def verify(self, a_pub, client_proof):
        """Returns M2 (server proof) or None."""
        a = be_int(a_pub)
        if a % N3072 == 0:
            return None
        u = be_int(sha512(_pad(a), _pad(self.B)))
        s = pow(a * pow(self.v, u, N3072) % N3072, self.b, N3072)
        key = sha512(_pad(s))
        hn, hg = sha512(_pad(N3072)), sha512(bytearray([G5]))
        m1 = sha512(bytearray([hn[i] ^ hg[i] for i in range(64)]), sha512(self.I), self.salt,
                    _pad(a), _pad(self.B), key)
        if m1 != bytearray(client_proof):
            return None
        self.K = key
        return sha512(_pad(a), m1, key)


def srp_client(username, password, salt, b_pub, a=None):
    """Controller side, for tests: returns (A, M1, K)."""
    a = be_int(a if a is not None else rand(32))
    big_a = pow(G5, a, N3072)
    bb = be_int(b_pub)
    k = be_int(sha512(_pad(N3072), _pad(G5)))
    x = be_int(sha512(salt, sha512(bytearray(username), b':', bytearray(password))))
    u = be_int(sha512(_pad(big_a), _pad(bb)))
    s = pow((bb - k * pow(G5, x, N3072)) % N3072, a + u * x, N3072)
    key = sha512(_pad(s))
    hn, hg = sha512(_pad(N3072)), sha512(bytearray([G5]))
    m1 = sha512(bytearray([hn[i] ^ hg[i] for i in range(64)]), sha512(bytearray(username)),
                salt, _pad(big_a), _pad(bb), key)
    return _pad(big_a), m1, key


# ------------------------------------------------------------------ TLV8
T_METHOD, T_IDENTIFIER, T_SALT, T_PUBLIC_KEY, T_PROOF, T_ENCRYPTED, T_STATE, T_ERROR = 0, 1, 2, 3, 4, 5, 6, 7
T_RETRY_DELAY, T_CERTIFICATE, T_SIGNATURE, T_PERMISSIONS, T_FLAGS = 8, 9, 10, 11, 0x13
TLV_NAMES = {0: 'Method', 1: 'Identifier', 2: 'Salt', 3: 'PublicKey', 4: 'Proof', 5: 'EncryptedData',
             6: 'State', 7: 'Error', 8: 'RetryDelay', 9: 'Certificate', 10: 'Signature',
             11: 'Permissions', 12: 'FragmentData', 13: 'FragmentLast', 0x13: 'Flags',
             0xff: 'Separator'}


def tlv_encode(items):
    out = bytearray()
    for t, v in items:
        v = bytearray(v)
        if not v:
            out += bytearray([t, 0])
        for i in range(0, len(v), 255):
            chunk = v[i:i + 255]
            out += bytearray([t, len(chunk)]) + chunk
    return out


def tlv_decode(data):
    """List of (type, value); consecutive fragments of one type are joined."""
    data = bytearray(data)
    items, i, last = [], 0, None
    while i + 2 <= len(data):
        t, n = data[i], data[i + 1]
        v = data[i + 2:i + 2 + n]
        if t == last and items and len(items[-1][1]) % 255 == 0 and len(items[-1][1]) > 0:
            items[-1] = (t, items[-1][1] + v)
        else:
            items.append((t, bytearray(v)))
        last = t
        i += 2 + n
    return items


def tlv_get(items, t):
    for k, v in items:
        if k == t:
            return v
    return None


def tlv_describe(items):
    parts = []
    for t, v in items:
        name = TLV_NAMES.get(t, 'T%d' % t)
        if len(v) <= 4:
            parts.append('%s=%s' % (name, binascii.hexlify(B(v)).decode('ascii')))
        else:
            parts.append('%s[%d]' % (name, len(v)))
    return ' '.join(parts)


# ------------------------------------------------------------------ self-test (RFC vectors)
def _h(s):
    return bytearray(binascii.unhexlify(s.replace(' ', '').encode('ascii')))


def selftest():
    ok = True

    def check(name, got, want):
        if bytearray(got) != bytearray(want):
            print('FAIL %s:\n  got  %s\n  want %s' % (name, binascii.hexlify(B(got)), binascii.hexlify(B(want))))
            return False
        return True
    # RFC 8439 2.8.2 AEAD
    key = _h('808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f')
    nonce = _h('070000004041424344454647')
    aad = _h('50515253c0c1c2c3c4c5c6c7')
    pt = bytearray(b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for "
                   b"the future, sunscreen would be it.")
    ct = aead_encrypt(key, nonce, pt, aad)
    ok &= check('aead tag', ct[-16:], _h('1ae10b594f09e26a7e902ecbd0600691'))
    ok &= check('aead ct head', ct[:16], _h('d31a8d34648e60db7b86afbc53ef7ec2'))
    ok &= check('aead roundtrip', aead_decrypt(key, nonce, ct, aad) or b'', pt)
    if aead_decrypt(key, nonce, ct[:-1] + bytearray([ct[-1] ^ 1]), aad) is not None:
        print('FAIL aead accepted a bad tag')
        ok = False
    # RFC 7748 5.2 X25519 vector 1
    ok &= check('x25519', x25519(_h('a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4'),
                                 _h('e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c')),
                _h('c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552'))
    # RFC 7748 6.1 Diffie-Hellman (Alice's public key)
    ok &= check('x25519 base', x25519_base(_h('77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a')),
                _h('8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a'))
    # RFC 8032 7.1 TEST 1 (empty message)
    seed = _h('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
    pub = ed25519_public(seed)
    ok &= check('ed25519 pub', pub, _h('d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a'))
    sig = ed25519_sign(seed, b'')
    ok &= check('ed25519 sig', sig, _h('e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155'
                                        '5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b'))
    if not ed25519_verify(pub, b'', sig) or ed25519_verify(pub, b'x', sig):
        print('FAIL ed25519 verify')
        ok = False
    # FIPS-197 C.1 AES-128
    ok &= check('aes128', aes128_encrypt_block(_expand_key(_h('000102030405060708090a0b0c0d0e0f')),
                                                _h('00112233445566778899aabbccddeeff')),
                _h('69c4e0d86a7b0430d8cdb78070b4c55a'))
    # SP 800-38A F.5.1 CTR-AES128 (first two blocks), with the keystream split across calls
    c = AesCtr(_h('2b7e151628aed2a6abf7158809cf4f3c'), _h('f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff'))
    got = c.crypt(_h('6bc1bee22e409f96e93d7e117393172a')[:5]) + c.crypt(
        _h('6bc1bee22e409f96e93d7e117393172a')[5:] + _h('ae2d8a571e03ac9c9eb76fac45af8e51'))
    ok &= check('aes ctr', got, _h('874d6191b620e3261bef6864990db6ce9806f66b7970fdff8617187bb9fffdff'))
    # RFC 5869 does not cover SHA-512; HKDF is checked against the libraries in test_against_libs.py
    # SRP round trip and a wrong code
    srv = SrpServer(b'Pair-Setup', b'3939')
    a_pub, m1, k_cli = srp_client(b'Pair-Setup', b'3939', srv.salt, srv.public())
    m2 = srv.verify(a_pub, m1)
    if m2 is None or srv.K != k_cli or m2 != sha512(a_pub, m1, k_cli):
        print('FAIL srp round trip')
        ok = False
    srv2 = SrpServer(b'Pair-Setup', b'3939')
    a_pub, m1, _k = srp_client(b'Pair-Setup', b'1234', srv2.salt, srv2.public())
    if srv2.verify(a_pub, m1) is not None:
        print('FAIL srp accepted a wrong code')
        ok = False
    if pow(2, N3072 - 1, N3072) != 1 or len(int_be(N3072, NLEN)) != NLEN:
        print('FAIL N3072')
        ok = False
    # TLV8 fragmentation
    items = [(T_STATE, [2]), (T_SALT, rand(16)), (T_PUBLIC_KEY, rand(384)), (T_PROOF, rand(64))]
    back = tlv_decode(tlv_encode(items))
    if [(t, bytearray(v)) for t, v in items] != back:
        print('FAIL tlv8')
        ok = False
    print('cp_crypto SELFTEST %s' % ('PASS' if ok else 'FAIL'))
    return ok


if __name__ == '__main__':
    import sys
    sys.exit(0 if selftest() else 1)
