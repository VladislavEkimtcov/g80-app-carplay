/* cpdsp: the car's loudspeakers taken out of the car's microphone (spec 80 section 12.2).
 *
 * The car has no echo canceller for us (docs/54 section 4), and nobody tells how long a sample is on its way: pipe, aplay's
 * buffer, amplifier, air, arecord, 64 ms at a time. So the delay is measured from the sound itself: both signals at
 * 2 kHz, correlated by phase (GCC-PHAT) and averaged over some looks. It is counted in samples, not in milliseconds,
 * because reads and writes come in lumps while the two counts run evenly. Then SpeexDSP's canceller (third_party/speexdsp, BSD) takes the echo out and its preprocessor the
 * rest, with some of the road noise.
 */
#include "cpdsp.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>
#if defined(__SSE2__)
#include <xmmintrin.h>
#endif

#include "config.h"
#include "speex/speex_echo.h"
#include "speex/speex_preprocess.h"
#include "fftwrap.h"

#define RATE 16000
#define TAIL 2560                       /* 160 ms: the cabin, and the margin below */
#define MARGIN 320                      /* the filter starts 20 ms before the echo that was found */
#define FAR_LEN 32768                   /* 2 s, a power of two */
#define DEC 8                           /* 2 kHz for the delay */
#define HIST 4096                       /* 2 s at 2 kHz, a power of two */
#define WIN 1600                        /* 0.8 s compared at a time */
#define LAGS 2200                       /* up to 1.1 s of delay, less LEAD */
#define NFFT 4096                       /* >= WIN + LAGS */
#define NFINE 16384                     /* 1 s, half of it silence: the delay to one sample */
#define LEAD 200                        /* the newest 0.1 s written cannot be an echo yet; room for lumps */
#define SURE 9.0f                       /* peak over the rest of the correlation */
#define EVERY 25                        /* frames between two looks: 0.5 s */
#define FAR_RMS 60.0f                   /* quieter is not worth listening for */

typedef struct {
    float v[HIST];
    int64_t n;                          /* values so far */
    float acc, dc, prev;
    int k;
} dec_t;

struct cpdsp {
    SpeexEchoState *echo;
    SpeexPreprocessState *pre;
    int16_t far[FAR_LEN], mic[FAR_LEN];
    int64_t far_n, near_n;              /* samples so far */
    dec_t df, dn, dr;                   /* loudspeakers, microphone, what is left */
    int locked, ready, far_now;
    int64_t off;                        /* loudspeaker sample = microphone sample + off */
    int cand_seen;
    int64_t cand;
    void *fft, *fft16;
    float fa[NFINE], fb[NFINE], fx[NFINE];
    float xs[NFFT];                     /* the averaged cross spectrum */
    int looks;
    int64_t k;                          /* loudspeaker value = microphone value + k - lag, for all looks alike */
    int frames, bad, good, warm, kept;
    float e_mic, e_out, leak;
};

/* ------------------------------------------------------------------ 2 kHz copies */
static void dec_put(dec_t *d, const int16_t *s, int n)
{
    for (int i = 0; i < n; i++) {
        d->acc += (float)s[i];
        if (++d->k == DEC) {
            float x = d->acc / DEC;
            d->dc += (x - d->dc) * 0.02f;
            x -= d->dc;
            d->v[d->n++ & (HIST - 1)] = x - 0.7f * d->prev;     /* flatter: a sharper peak */
            d->prev = x;
            d->acc = 0;
            d->k = 0;
        }
    }
}

/* |correlation| of b's newest WIN values with a's, a being `lag` values older than its newest; 0..1 */
static float corr(const dec_t *a, const dec_t *b, int64_t a_end)
{
    float ab = 0, aa = 1, bb = 1;
    if (a_end > a->n || a_end - WIN < 0 || a->n - (a_end - WIN) > HIST || b->n < WIN)
        return 0;
    unsigned ia = (unsigned)(a_end - WIN), ib = (unsigned)(b->n - WIN);
    for (int i = 0; i < WIN; i++) {
        float x = a->v[(ia + (unsigned)i) & (HIST - 1)], y = b->v[(ib + (unsigned)i) & (HIST - 1)];
        ab += x * y;
        aa += x * x;
        bb += y * y;
    }
    return fabsf(ab) / sqrtf(aa * bb);
}

static float dec_rms(const dec_t *d, int64_t end)
{
    float e = 0;
    if (end - WIN < 0 || end > d->n || d->n - (end - WIN) > HIST)
        return 0;
    for (int i = 0; i < WIN; i++) {
        float x = d->v[(unsigned)(end - WIN + i) & (HIST - 1)];
        e += x * x;
    }
    return sqrtf(e / WIN);
}

/* The delay to one sample (the 2 kHz copies give it to 8): what was learned in the last stream must fit this one. */
static int64_t fine(cpdsp_t *d, int64_t off)
{
    enum { LEN = NFINE / 2, SPAN = 32 };
    int64_t from = d->near_n - LEN, at = from + off - MARGIN, best = off;
    float *a = d->fa, *b = d->fb, *x = d->fx, top = 0;
    if (from < 0 || at < 0 || at + LEN > d->far_n || d->far_n - at > FAR_LEN)
        return off;
    memset(a, 0, sizeof d->fa);
    memset(b, 0, sizeof d->fb);
    for (int i = 0; i < LEN; i++) {
        a[i] = d->far[(at + i) & (FAR_LEN - 1)];
        b[i] = d->mic[(from + i) & (FAR_LEN - 1)];
    }
    spx_fft(d->fft16, a, x);
    memcpy(a, x, sizeof d->fa);
    spx_fft(d->fft16, b, x);
    memcpy(b, x, sizeof d->fb);
    a[0] = a[NFINE - 1] = 0;
    for (int i = 1; i < NFINE - 1; i += 2) {
        float re = a[i] * b[i] + a[i + 1] * b[i + 1], im = a[i + 1] * b[i] - a[i] * b[i + 1];
        float m = powf(re * re + im * im + 1e-12f, -0.45f);
        a[i] = re * m;
        a[i + 1] = im * m;
    }
    spx_ifft(d->fft16, a, x);
    for (int s = -SPAN; s <= SPAN; s++) {
        float v = fabsf(x[(s + NFINE) % NFINE]);
        if (v > top) {
            top = v;
            best = off + s;
        }
    }
    return best;
}

/* The delay from what both signals have in common, whatever the voice sounds like: *lag in values of 2 kHz; returns
 * how far the peak stands out. */
static float delay_look(cpdsp_t *d, int *lag)
{
    float a[NFFT], b[NFFT], x[NFFT];
    int64_t from = d->dn.n - WIN;
    if (!d->looks)
        d->k = d->df.n - d->dn.n + LEAD;
    if (from < 0)
        return 0;
    memset(b, 0, sizeof b);
    for (int i = 0; i < NFFT; i++) {    /* the last WIN of `a` are the ones without delay */
        int64_t at = from + d->k + i - LAGS;
        a[i] = i < WIN + LAGS && at >= 0 && at < d->df.n && d->df.n - at <= HIST ? d->df.v[at & (HIST - 1)] : 0;
        if (i < WIN)
            b[i] = d->dn.v[(from + i) & (HIST - 1)];
    }
    spx_fft(d->fft, a, x);
    memcpy(a, x, sizeof a);
    spx_fft(d->fft, b, x);
    memcpy(b, x, sizeof b);
    float keep = d->looks < 4 ? (float)d->looks / (float)(d->looks + 1) : 0.8f;
    d->looks++;
    a[0] = a[NFFT - 1] = 0;
    for (int i = 1; i < NFFT - 1; i += 2) {             /* conj(b) * a: its peak is at LAGS - lag */
        float re = a[i] * b[i] + a[i + 1] * b[i + 1], im = a[i + 1] * b[i] - a[i] * b[i + 1];
        d->xs[i] = d->xs[i] * keep + re * (1 - keep);
        d->xs[i + 1] = d->xs[i + 1] * keep + im * (1 - keep);
        float m = powf(d->xs[i] * d->xs[i] + d->xs[i + 1] * d->xs[i + 1] + 1e-12f, -0.45f);
        a[i] = d->xs[i] * m;
        a[i + 1] = d->xs[i + 1] * m;
    }
    spx_ifft(d->fft, a, x);
    float top = 0, sum = 1e-20f;
    for (int i = 0; i < LAGS; i++) {
        float v = fabsf(x[LAGS - i]);
        sum += v * v;
        if (v > top)
            top = v, *lag = i;
    }
    return top / sqrtf(sum / LAGS);
}

static void start_over(cpdsp_t *d, int64_t off)
{
    off = fine(d, off);
    d->off = off;
    d->locked = 1;
    d->ready = d->bad = d->good = 0;
    d->e_mic = d->e_out = 0;
    d->leak = d->warm ? 0.4f : 1;
    if (!d->warm)
        speex_echo_state_reset(d->echo);
    d->kept = d->warm;
    d->warm = 0;                        /* one chance: if it does not fit after all, it starts from nothing */
}

/* Twice a second: where is the echo, and is it gone? */
static void look(cpdsp_t *d)
{
    int64_t end = d->df.n;
    if (d->locked) {
        int64_t at = d->dn.n + d->off / DEC;            /* where the filter begins */
        if (dec_rms(&d->df, at < end ? at : end) < FAR_RMS / 4)
            return;                                     /* nothing was said: nothing to judge */
        float left = 0;
        for (int k = 0; k <= 160; k += 2) {             /* the echo is in the 80 ms after it */
            float c = corr(&d->df, &d->dr, at - k);
            left = c > left ? c : left;
        }
        d->leak += (left - d->leak) * 0.5f;
        float gone = d->e_out > 1 ? d->e_mic / d->e_out : 1;
        if (d->kept && d->e_out > d->e_mic) {           /* what was kept does not fit after all */
            speex_echo_state_reset(d->echo);
            d->e_mic = d->e_out = 0;
        }
        d->kept = 0;
        if (gone > 10.0f || (d->leak < 0.25f && gone > 4.0f))
            d->good++;
        else
            d->good = 0;
        d->bad = d->leak > 0.40f && gone < 4.0f ? d->bad + 1 : 0;
        if (d->good >= 2)
            d->ready = 1;
        if (d->bad >= 3) {
            d->ready = 0;
            if (d->bad == 6)            /* three seconds of speech and nothing learned: from the start */
                speex_echo_state_reset(d->echo);
        }
        if (d->ready && d->leak < 0.25f && d->frames % (8 * EVERY))
            return;                                     /* fine; look for a drift every 4 s */
    }
    int lag = 0;
    float top = delay_look(d, &lag);
    if (top < SURE / 2)
        return;
    int64_t off = (d->k - lag) * DEC + MARGIN;
    if (d->locked && off <= d->off + MARGIN * 3 / 4 && off >= d->off - TAIL / 3) {
        d->cand_seen = 0;
        return;                                         /* inside the filter: another reflection, or a small drift */
    }
    if (d->cand_seen && llabs(off - d->cand) <= 32) {
        start_over(d, off);
        d->cand_seen = 0;
    } else if (!d->locked && top > SURE) {
        start_over(d, off);
    } else {
        d->cand = off;
        d->cand_seen = 1;
    }
}

/* ------------------------------------------------------------------ the outside */
cpdsp_t *cpdsp_new(void)
{
    cpdsp_t *d = calloc(1, sizeof *d);
    spx_int32_t rate = RATE, on = 1, es = -45, esa = -20;
    if (!d)
        return NULL;
    d->echo = speex_echo_state_init(CPDSP_FRAME, TAIL);
    d->pre = speex_preprocess_state_init(CPDSP_FRAME, RATE);
    d->fft = spx_fft_init(NFFT);
    d->fft16 = spx_fft_init(NFINE);
    if (!d->echo || !d->pre || !d->fft || !d->fft16) {
        cpdsp_free(d);
        return NULL;
    }
    speex_echo_ctl(d->echo, SPEEX_ECHO_SET_SAMPLING_RATE, &rate);
    speex_preprocess_ctl(d->pre, SPEEX_PREPROCESS_SET_ECHO_STATE, d->echo);
    speex_preprocess_ctl(d->pre, SPEEX_PREPROCESS_SET_DENOISE, &on);
    speex_preprocess_ctl(d->pre, SPEEX_PREPROCESS_SET_ECHO_SUPPRESS, &es);
    speex_preprocess_ctl(d->pre, SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE, &esa);
    cpdsp_restart(d, 12);
    d->warm = 0;
    return d;
}

void cpdsp_restart(cpdsp_t *d, int denoise_db)
{
    spx_int32_t ns = -denoise_db;
#if defined(__SSE2__)
    _mm_setcsr(_mm_getcsr() | 0x8040);  /* tiny numbers are zero: they cost a hundred times more on this processor;
                                           a setting of the thread, and each stream has its own */
#endif
    speex_preprocess_ctl(d->pre, SPEEX_PREPROCESS_SET_NOISE_SUPPRESS, &ns);
    d->warm = d->ready;                 /* the filter fits this car: the next lock keeps it */
    d->locked = d->ready = d->far_now = d->cand_seen = d->frames = d->bad = d->good = d->kept = 0;
    d->far_n = d->near_n = d->off = 0;
    d->looks = 0;
    memset(d->xs, 0, sizeof d->xs);
    memset(&d->df, 0, sizeof d->df);
    memset(&d->dn, 0, sizeof d->dn);
    memset(&d->dr, 0, sizeof d->dr);
    d->e_mic = d->e_out = 0;
    d->leak = 1;
}

void cpdsp_free(cpdsp_t *d)
{
    if (!d)
        return;
    if (d->pre)
        speex_preprocess_state_destroy(d->pre);
    if (d->echo)
        speex_echo_state_destroy(d->echo);
    if (d->fft)
        spx_fft_destroy(d->fft);
    if (d->fft16)
        spx_fft_destroy(d->fft16);
    free(d);
}

void cpdsp_far(cpdsp_t *d, const int16_t *s, int n)
{
    for (int i = 0; i < n; i++)
        d->far[(d->far_n + i) & (FAR_LEN - 1)] = s[i];
    d->far_n += n;
    dec_put(&d->df, s, n);
}

void cpdsp_skip(cpdsp_t *d, int n)
{
    int16_t z[CPDSP_FRAME] = { 0 };
    d->near_n += n;
    for (; n > 0; n -= CPDSP_FRAME) {
        int k = n < CPDSP_FRAME ? n : CPDSP_FRAME;
        dec_put(&d->dn, z, k);
        dec_put(&d->dr, z, k);
    }
}

static float energy(const int16_t *s)
{
    float e = 0;
    for (int i = 0; i < CPDSP_FRAME; i++)
        e += (float)s[i] * (float)s[i];
    return e / CPDSP_FRAME;
}

void cpdsp_near(cpdsp_t *d, const int16_t *mic, int16_t *out)
{
    int16_t ref[CPDSP_FRAME];
    float ef = 0;
    dec_put(&d->dn, mic, CPDSP_FRAME);
    for (int i = 0; i < CPDSP_FRAME; i++)
        d->mic[(d->near_n + i) & (FAR_LEN - 1)] = mic[i];
    if (d->locked) {
        int64_t at = d->near_n + d->off;
        for (int i = 0; i < CPDSP_FRAME; i++) {
            int64_t k = at + i;
            ref[i] = k >= 0 && k < d->far_n && d->far_n - k <= FAR_LEN ? d->far[k & (FAR_LEN - 1)] : 0;
        }
        ef = energy(ref);
        speex_echo_cancellation(d->echo, mic, ref, out);
    } else {
        memcpy(out, mic, sizeof ref);
        for (int i = 0; i < CPDSP_FRAME && d->far_n >= CPDSP_FRAME; i++)
            ref[i] = d->far[(d->far_n - CPDSP_FRAME + i) & (FAR_LEN - 1)];
        ef = d->far_n >= CPDSP_FRAME ? energy(ref) : 0;
    }
    d->near_n += CPDSP_FRAME;
    dec_put(&d->dr, out, CPDSP_FRAME);
    d->far_now = ef > FAR_RMS * FAR_RMS;
    if (d->locked && d->far_now) {
        d->e_mic += (energy(mic) - d->e_mic) * 0.04f;
        d->e_out += (energy(out) - d->e_out) * 0.04f;
    }
    if (d->locked)
        speex_preprocess_run(d->pre, out);
    else
        speex_preprocess_estimate_update(d->pre, out);          /* it learns the road; the sound goes on as it is */
    if (++d->frames % EVERY == 0)
        look(d);
}

void cpdsp_info(const cpdsp_t *d, cpdsp_info_t *i)
{
    i->locked = d->locked;
    i->ready = d->ready;
    i->far = d->far_now;
    i->delay_ms = d->locked ? (int)((d->far_n - d->near_n - d->off + MARGIN) * 1000 / RATE) : -1;
    i->erle_db = d->e_out > 1 && d->e_mic > 0 ? (int)(10.0f * log10f(d->e_mic / d->e_out)) : 0;
    i->leak = (int)(d->leak * 100);
}
