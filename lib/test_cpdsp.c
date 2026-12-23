/* Host test of cpdsp: a car made of numbers (delay, reflections, a loudspeaker that is not linear, road noise, two
 * clocks that drift, both sides talking). Exit code 0 = all right. Run by test_cp_siri.py. */
#include "cpdsp.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define FS 16000
#define SECS 30
#define N (FS * SECS)
#define TAPS 1200

static int failed, count;
static unsigned rs = 1;
static float rnd(void)
{
    rs = rs * 1103515245u + 12345u;
    return (float)((rs >> 16) & 0x7fff) / 16384.0f - 1.0f;
}

static void check(int ok, const char *what, float a, float b)
{
    count++;
    if (!ok) {
        failed++;
        printf("FAIL cpdsp %s (%.1f %.1f)\n", what, a, b);
    }
}

/* Something like speech: a pitch that wanders and a hiss, two moving resonances, syllables and pauses. */
static void speech(float *out, int n, unsigned seed, float level)
{
    float ph = 0, y1[2] = { 0, 0 }, y2[2] = { 0, 0 }, f[2] = { 500, 1500 }, env = 0, to = 0, pitch = 120, hiss = 0.3f;
    rs = seed;
    for (int i = 0; i < n; i++) {
        if (i % 1600 == 0) {            /* ten times a second something else */
            to = rnd() > -0.4f ? 0.4f + 0.6f * fabsf(rnd()) : 0.0f;
            f[0] = 450 + 250 * rnd();
            f[1] = 1700 + 800 * rnd();
            pitch = 130 + 40 * rnd();
            hiss = rnd() > 0.5f ? 1.0f : 0.15f;
        }
        env += (to - env) * 0.004f;
        ph += pitch / FS;
        float x = hiss * rnd() * 0.5f;
        if (ph >= 1)
            ph -= 1, x += 8.0f * (1 - hiss);
        float y = 0;
        for (int k = 0; k < 2; k++) {
            float r = 0.96f, w = 2 * cosf(6.2831853f * f[k] / FS) * r;
            float v = x + w * y1[k] - r * r * y2[k];
            y2[k] = y1[k], y1[k] = v;
            y += v;
        }
        out[i] = level * env * y * 0.12f;
    }
}

static float level_db(const float *x, float from, float to)
{
    float e = 1e-3f;
    for (int i = (int)(from * FS); i < (int)(to * FS); i++)
        e += x[i] * x[i];
    return 10 * log10f(e / ((to - from) * FS));
}

/* how much of `want` is in `got`, at the best shift up to 40 ms: 0..1 */
static float likeness(const float *want, const float *got, float from, float to)
{
    float best = 0;
    for (int s = 0; s < 640; s += 4) {
        float ab = 0, aa = 1, bb = 1;
        for (int i = (int)(from * FS); i < (int)(to * FS); i++) {
            ab += want[i - s] * got[i];
            aa += want[i - s] * want[i - s];
            bb += got[i] * got[i];
        }
        float c = fabsf(ab) / sqrtf(aa * bb);
        best = c > best ? c : best;
    }
    return best;
}

static float far_s[N], near_s[N], echo[N], mic[N], out[N], h[TAPS];

static void run(cpdsp_t *d, const char *tag, int delay_ms, float gain, float drift, unsigned seed, int warm, float want)
{
    char w[120];
    int delay = delay_ms * FS / 1000, ready_at = -1, lock_at = -1;
    float quiet = 0;
    speech(far_s, N, seed, 5000);
    speech(near_s, N, seed + 77, 4000);
    memset(near_s, 0, sizeof(float) * 14 * FS);
    memset(far_s, 0, sizeof(float) * FS / 2);
    memset(far_s + 24 * FS, 0, sizeof(float) * 3 * FS);         /* the near side alone, 24 to 27 s */
    for (int i = 27 * FS; i < N; i++)
        near_s[i] = 0;
    rs = 5;                             /* the same car every time */
    for (int i = 0; i < TAPS; i++)
        quiet += (h[i] = i < 8 ? 0 : (i == 8 ? 3.0f : rnd()) * expf(-(float)i / 350)) * h[i];
    for (int i = 0; i < N; i++) {
        float e = 0, at = (float)i * drift;                     /* the far side's clock runs on */
        int k0 = i - delay - (int)at;
        float fr = at - (float)(int)at;
        for (int k = 0; k < TAPS && k0 - k > 0; k++)
            e += h[k] * (far_s[k0 - k] * (1 - fr) + far_s[k0 - k - 1] * fr);
        e *= gain / sqrtf(quiet);
        echo[i] = 20000 * tanhf(e / 20000);
        mic[i] = echo[i] + near_s[i] + 40 * rnd();
        mic[i] = mic[i] > 32767 ? 32767 : mic[i] < -32768 ? -32768 : mic[i];
    }
    cpdsp_restart(d, 12);
    for (int i = 0; i + CPDSP_FRAME <= N; i += CPDSP_FRAME) {
        int16_t a[CPDSP_FRAME], b[CPDSP_FRAME], c[CPDSP_FRAME];
        cpdsp_info_t t;
        for (int j = 0; j < CPDSP_FRAME; j++)
            a[j] = (int16_t)far_s[i + j], b[j] = (int16_t)mic[i + j];
        /* the player takes its samples in lumps of 60 ms */
        if (i / CPDSP_FRAME % 3 == 0)
            for (int m = 0; m < 3 && i + (m + 1) * CPDSP_FRAME <= N; m++) {
                for (int j = 0; j < CPDSP_FRAME; j++)
                    a[j] = (int16_t)far_s[i + m * CPDSP_FRAME + j];
                cpdsp_far(d, a, CPDSP_FRAME);
            }
        cpdsp_near(d, b, c);
        for (int j = 0; j < CPDSP_FRAME; j++)
            out[i + j] = c[j];
        cpdsp_info(d, &t);
        if (t.locked && lock_at < 0)
            lock_at = i * 1000 / FS;
        if (t.ready && ready_at < 0)
            ready_at = i * 1000 / FS;
        if (i == 13 * FS) {
            snprintf(w, sizeof w, "%s: the delay is found", tag);
            check(t.locked && abs(t.delay_ms - delay_ms) <= 75, w, (float)t.delay_ms, (float)delay_ms);
        }
    }
    snprintf(w, sizeof w, "%s: learned within %s", tag, warm ? "3.5 s of the first look, it is the same car" : "9 s");
    check(ready_at >= 0 && ready_at < (warm ? lock_at + 3500 : 9000), w, (float)ready_at, (float)lock_at);
    float e1 = level_db(echo, 10, 14), o1 = level_db(out, 10, 14);
    snprintf(w, sizeof w, "%s: the echo is gone, %.0f dB or into the road's noise", tag, want);
    check(o1 < e1 - want || o1 < 24, w, e1, o1);
    float both = likeness(near_s, out, 16, 22), was = likeness(near_s, mic, 16, 22);
    snprintf(w, sizeof w, "%s: both talk: the near side is heard", tag);
    check(both > 0.6f && both > was, w, both * 100, was * 100);
    float alone = likeness(near_s, out, 24.5f, 26.5f);
    snprintf(w, sizeof w, "%s: the near side alone is left as it is", tag);
    check(alone > 0.8f, w, alone * 100, level_db(out, 24.5f, 26.5f) - level_db(near_s, 24.5f, 26.5f));
    snprintf(w, sizeof w, "%s: and again after that", tag);
    check(level_db(out, 28, 30) < level_db(echo, 28, 30) - (want - 4) || level_db(out, 28, 30) < 24, w, level_db(echo, 28, 30),
          level_db(out, 28, 30));
}

int main(void)
{
    cpdsp_t *d = cpdsp_new();
    run(d, "210 ms", 210, 0.7f, 0, 3, 0, 24);
    run(d, "the next call", 214, 0.7f, 0, 9, 1, 24);
    cpdsp_free(d);
    d = cpdsp_new();
    run(d, "340 ms, loud, clocks 60 ppm apart", 340, 1.3f, 60e-6f, 21, 0, 18);
    run(d, "another place in the buffers", 150, 1.0f, 0, 33, 0, 24);
    cpdsp_free(d);
    printf("cpdsp: %d checks, %d failed\n", count, failed);
    return failed != 0;
}
