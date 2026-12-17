/* ChaCha20-Poly1305 AEAD (RFC 8439) for the CarPlay screen stream, loaded from Python 2.6
 * with ctypes. Plain C89-ish + stdint, no dependencies: builds with the head unit's own
 * gcc 4.7.2 (i586-meego-linux, /usr/bin/gcc in the factory rootfs) and with clang on the Mac.
 *
 *   gcc -O2 -shared -fPIC -o libcpchacha.so cpchacha.c
 *
 * The head unit's gcc cannot compile (cc1 needs libgmp.so.3, not shipped; emulator 2026-11-24),
 * so make_sd.sh cross-compiles an i686 object on the Mac (clang -target i686-linux-gnu) and the
 * library is linked by the head unit's own linker (ld works) in the emulator guest.
 *
 * Poly1305 is the 26-bit-limb "donna-32" form (public-domain design by Andrew Moon).
 * Checked against tools/excursion8/cp_crypto.py (the pure-Python reference that the car
 * runs) and the RFC 8439 2.8.2 vector by tools/decodecard/test_cpchacha.py.
 */
#include <stdint.h>

/* freestanding: no libc headers needed, so the Mac can cross-compile it (see make_sd.sh) */
#define memcpy __builtin_memcpy
#define memset __builtin_memset

#define ROTL(v, n) (((v) << (n)) | ((v) >> (32 - (n))))
#define QR(a, b, c, d) \
    a += b; d ^= a; d = ROTL(d, 16); c += d; b ^= c; b = ROTL(b, 12); \
    a += b; d ^= a; d = ROTL(d, 8);  c += d; b ^= c; b = ROTL(b, 7)

static uint32_t ld32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void st32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

static void chacha_block(const uint32_t in[16], uint8_t out[64])
{
    uint32_t x[16];
    int i;
    memcpy(x, in, sizeof(x));
    for (i = 0; i < 10; i++) {
        QR(x[0], x[4], x[8], x[12]); QR(x[1], x[5], x[9], x[13]);
        QR(x[2], x[6], x[10], x[14]); QR(x[3], x[7], x[11], x[15]);
        QR(x[0], x[5], x[10], x[15]); QR(x[1], x[6], x[11], x[12]);
        QR(x[2], x[7], x[8], x[13]); QR(x[3], x[4], x[9], x[14]);
    }
    for (i = 0; i < 16; i++)
        st32(out + 4 * i, x[i] + in[i]);
}

static void chacha_init(uint32_t s[16], const uint8_t key[32], uint32_t counter, const uint8_t nonce[12])
{
    int i;
    s[0] = 0x61707865; s[1] = 0x3320646e; s[2] = 0x79622d32; s[3] = 0x6b206574;
    for (i = 0; i < 8; i++)
        s[4 + i] = ld32(key + 4 * i);
    s[12] = counter;
    s[13] = ld32(nonce); s[14] = ld32(nonce + 4); s[15] = ld32(nonce + 8);
}

/* out = in XOR keystream(key, counter, nonce); in and out may be the same buffer */
void cp_chacha20_xor(const uint8_t key[32], uint32_t counter, const uint8_t nonce[12],
                     const uint8_t *in, uint8_t *out, uint32_t len)
{
    uint32_t s[16];
    uint8_t ks[64];
    uint32_t off, i, n;
    chacha_init(s, key, counter, nonce);
    for (off = 0; off < len; off += 64) {
        chacha_block(s, ks);
        s[12]++;
        n = len - off < 64 ? len - off : 64;
        for (i = 0; i < n; i++)
            out[off + i] = in[off + i] ^ ks[i];
    }
}

/* ------------------------------------------------------------------ Poly1305 (donna-32) */
typedef struct {
    uint32_t r[5], h[5], pad[4];
    uint8_t buf[16];
    uint32_t left;
} poly_t;

static void poly_init(poly_t *st, const uint8_t key[32])
{
    st->r[0] = (ld32(key + 0)) & 0x3ffffff;
    st->r[1] = (ld32(key + 3) >> 2) & 0x3ffff03;
    st->r[2] = (ld32(key + 6) >> 4) & 0x3ffc0ff;
    st->r[3] = (ld32(key + 9) >> 6) & 0x3f03fff;
    st->r[4] = (ld32(key + 12) >> 8) & 0x00fffff;
    memset(st->h, 0, sizeof(st->h));
    st->pad[0] = ld32(key + 16); st->pad[1] = ld32(key + 20);
    st->pad[2] = ld32(key + 24); st->pad[3] = ld32(key + 28);
    st->left = 0;
}

static void poly_blocks(poly_t *st, const uint8_t *m, uint32_t len, uint32_t hibit)
{
    uint32_t r0 = st->r[0], r1 = st->r[1], r2 = st->r[2], r3 = st->r[3], r4 = st->r[4];
    uint32_t s1 = r1 * 5, s2 = r2 * 5, s3 = r3 * 5, s4 = r4 * 5;
    uint32_t h0 = st->h[0], h1 = st->h[1], h2 = st->h[2], h3 = st->h[3], h4 = st->h[4];
    uint64_t d0, d1, d2, d3, d4;
    uint32_t c;
    while (len >= 16) {
        h0 += (ld32(m + 0)) & 0x3ffffff;
        h1 += (ld32(m + 3) >> 2) & 0x3ffffff;
        h2 += (ld32(m + 6) >> 4) & 0x3ffffff;
        h3 += (ld32(m + 9) >> 6) & 0x3ffffff;
        h4 += (ld32(m + 12) >> 8) | hibit;
        d0 = (uint64_t)h0 * r0 + (uint64_t)h1 * s4 + (uint64_t)h2 * s3 + (uint64_t)h3 * s2 + (uint64_t)h4 * s1;
        d1 = (uint64_t)h0 * r1 + (uint64_t)h1 * r0 + (uint64_t)h2 * s4 + (uint64_t)h3 * s3 + (uint64_t)h4 * s2;
        d2 = (uint64_t)h0 * r2 + (uint64_t)h1 * r1 + (uint64_t)h2 * r0 + (uint64_t)h3 * s4 + (uint64_t)h4 * s3;
        d3 = (uint64_t)h0 * r3 + (uint64_t)h1 * r2 + (uint64_t)h2 * r1 + (uint64_t)h3 * r0 + (uint64_t)h4 * s4;
        d4 = (uint64_t)h0 * r4 + (uint64_t)h1 * r3 + (uint64_t)h2 * r2 + (uint64_t)h3 * r1 + (uint64_t)h4 * r0;
        c = (uint32_t)(d0 >> 26); h0 = (uint32_t)d0 & 0x3ffffff;
        d1 += c; c = (uint32_t)(d1 >> 26); h1 = (uint32_t)d1 & 0x3ffffff;
        d2 += c; c = (uint32_t)(d2 >> 26); h2 = (uint32_t)d2 & 0x3ffffff;
        d3 += c; c = (uint32_t)(d3 >> 26); h3 = (uint32_t)d3 & 0x3ffffff;
        d4 += c; c = (uint32_t)(d4 >> 26); h4 = (uint32_t)d4 & 0x3ffffff;
        h0 += c * 5; c = h0 >> 26; h0 &= 0x3ffffff;
        h1 += c;
        m += 16; len -= 16;
    }
    st->h[0] = h0; st->h[1] = h1; st->h[2] = h2; st->h[3] = h3; st->h[4] = h4;
}

static void poly_update(poly_t *st, const uint8_t *m, uint32_t len)
{
    uint32_t n, want;
    if (st->left) {
        want = 16 - st->left;
        n = len < want ? len : want;
        memcpy(st->buf + st->left, m, n);
        st->left += n; m += n; len -= n;
        if (st->left < 16)
            return;
        poly_blocks(st, st->buf, 16, 1u << 24);
        st->left = 0;
    }
    n = len & ~15u;
    if (n) {
        poly_blocks(st, m, n, 1u << 24);
        m += n; len -= n;
    }
    if (len) {
        memcpy(st->buf, m, len);
        st->left = len;
    }
}

static void poly_finish(poly_t *st, uint8_t mac[16])
{
    uint32_t h0, h1, h2, h3, h4, c, g0, g1, g2, g3, g4, mask;
    uint64_t f;
    if (st->left) {
        uint32_t i = st->left;
        st->buf[i++] = 1;
        while (i < 16) st->buf[i++] = 0;
        poly_blocks(st, st->buf, 16, 0);
    }
    h0 = st->h[0]; h1 = st->h[1]; h2 = st->h[2]; h3 = st->h[3]; h4 = st->h[4];
    c = h1 >> 26; h1 &= 0x3ffffff;
    h2 += c; c = h2 >> 26; h2 &= 0x3ffffff;
    h3 += c; c = h3 >> 26; h3 &= 0x3ffffff;
    h4 += c; c = h4 >> 26; h4 &= 0x3ffffff;
    h0 += c * 5; c = h0 >> 26; h0 &= 0x3ffffff;
    h1 += c;
    g0 = h0 + 5; c = g0 >> 26; g0 &= 0x3ffffff;
    g1 = h1 + c; c = g1 >> 26; g1 &= 0x3ffffff;
    g2 = h2 + c; c = g2 >> 26; g2 &= 0x3ffffff;
    g3 = h3 + c; c = g3 >> 26; g3 &= 0x3ffffff;
    g4 = h4 + c - (1u << 26);
    mask = (g4 >> 31) - 1;
    g0 &= mask; g1 &= mask; g2 &= mask; g3 &= mask; g4 &= mask;
    mask = ~mask;
    h0 = (h0 & mask) | g0; h1 = (h1 & mask) | g1; h2 = (h2 & mask) | g2;
    h3 = (h3 & mask) | g3; h4 = (h4 & mask) | g4;
    h0 = (h0 | (h1 << 26)) & 0xffffffff;
    h1 = ((h1 >> 6) | (h2 << 20)) & 0xffffffff;
    h2 = ((h2 >> 12) | (h3 << 14)) & 0xffffffff;
    h3 = ((h3 >> 18) | (h4 << 8)) & 0xffffffff;
    f = (uint64_t)h0 + st->pad[0]; h0 = (uint32_t)f;
    f = (uint64_t)h1 + st->pad[1] + (f >> 32); h1 = (uint32_t)f;
    f = (uint64_t)h2 + st->pad[2] + (f >> 32); h2 = (uint32_t)f;
    f = (uint64_t)h3 + st->pad[3] + (f >> 32); h3 = (uint32_t)f;
    st32(mac + 0, h0); st32(mac + 4, h1); st32(mac + 8, h2); st32(mac + 12, h3);
}

void cp_poly1305(const uint8_t key[32], const uint8_t *m, uint32_t len, uint8_t mac[16])
{
    poly_t st;
    poly_init(&st, key);
    poly_update(&st, m, len);
    poly_finish(&st, mac);
}

static const uint8_t zeros[16];

/* RFC 8439 AEAD open. ct_tag = ciphertext + 16-byte tag (ct_len excludes the tag).
 * Returns 0 and writes ct_len bytes to out when the tag matches; -1 (out untouched) otherwise. */
int cp_aead_decrypt(const uint8_t key[32], const uint8_t nonce[12],
                    const uint8_t *aad, uint32_t aad_len,
                    const uint8_t *ct_tag, uint32_t ct_len, uint8_t *out)
{
    uint32_t s[16];
    uint8_t otk[64], mac[16], lens[16];
    poly_t st;
    int i, diff = 0;
    chacha_init(s, key, 0, nonce);
    chacha_block(s, otk);
    poly_init(&st, otk);
    poly_update(&st, aad, aad_len);
    if (aad_len % 16) poly_update(&st, zeros, 16 - aad_len % 16);
    poly_update(&st, ct_tag, ct_len);
    if (ct_len % 16) poly_update(&st, zeros, 16 - ct_len % 16);
    st32(lens, aad_len); st32(lens + 4, 0); st32(lens + 8, ct_len); st32(lens + 12, 0);
    poly_update(&st, lens, 16);
    poly_finish(&st, mac);
    for (i = 0; i < 16; i++)
        diff |= mac[i] ^ ct_tag[ct_len + i];
    if (diff)
        return -1;
    cp_chacha20_xor(key, 1, nonce, ct_tag, out, ct_len);
    return 0;
}

/* RFC 8439 AEAD seal (the simulated phone of excursion 14 uses it to replay and to make audio).
 * Writes pt_len bytes of ciphertext and then the 16-byte tag to out (out must hold pt_len + 16). */
void cp_aead_encrypt(const uint8_t key[32], const uint8_t nonce[12],
                     const uint8_t *aad, uint32_t aad_len,
                     const uint8_t *pt, uint32_t pt_len, uint8_t *out)
{
    uint32_t s[16];
    uint8_t otk[64], lens[16];
    poly_t st;
    cp_chacha20_xor(key, 1, nonce, pt, out, pt_len);
    chacha_init(s, key, 0, nonce);
    chacha_block(s, otk);
    poly_init(&st, otk);
    poly_update(&st, aad, aad_len);
    if (aad_len % 16) poly_update(&st, zeros, 16 - aad_len % 16);
    poly_update(&st, out, pt_len);
    if (pt_len % 16) poly_update(&st, zeros, 16 - pt_len % 16);
    st32(lens, aad_len); st32(lens + 4, 0); st32(lens + 8, pt_len); st32(lens + 12, 0);
    poly_update(&st, lens, 16);
    poly_finish(&st, out + pt_len);
}

/* library self-check for the card: 1 = alive */
int cp_version(void) { return 1; }
