/* cpsiri: two-way voice with the phone: Siri, calls, voice apps (spec 80 section 12).
 *
 *   phone --type 100, 16 kHz mono, RTP--> decrypt --> 48 kHz stereo --> aplay (plughw:0,0) --> car speakers
 *                                                          | (cpdsp: what the speakers said)      | (air)
 *   phone <--RTP, encrypted-- 20 ms packets <-- echo out <-- left channel <-- arecord (hw:1,0,3) <-- microphone
 *
 * Its own process, so that a recorder stuck in the driver can never hold up the music or the receiver. The device
 * settings are the factory voice recognition's (AppVR: S16_LE, 16000 Hz, stereo, period 1024, the first 3 reads
 * thrown away, left channel; docs/56 of the lab).
 *
 *   packet = [RTP 12][ciphertext][tag 16][nonce 8 LE], ChaCha20-Poly1305, AAD = RTP bytes 4..12, payload S16_BE
 *
 *   cpsiri --player CMD --recorder CMD [--mic-status PATH] [--clock 1] [--duplex 1] [--aec 0] [--no-dsp] [--ssrc HEX]
 *   cpsiri --version | --vector (one packet with fixed numbers, for the tests)
 *
 * stdin, one command per line (its end = quit):
 *   arm                               microphone and speaker open, nothing is sent yet (the button is held)
 *   open OUTKEY INKEY ADDR SCOPE PORT [call]  the phone's stream: its two keys, its address and its microphone port
 *                                     -> "port N"; call = people are talking, not Siri
 *   listen                            the button was pressed: the microphone is open whatever Siri is saying
 *   close                             the stream is over: the microphone closes now, the speaker when it has said all
 *   level DB                          how loud the other side is, -12..12 dB (from the start: 0)
 *   quit
 * stdout: port N | error TEXT | mic start | mic ok FORM | mic end RC | player start | player end RC | st KEY=VALUE ...
 *
 * The car cancels no echo for us, so cpdsp does. Until it has learned the car (some 5 s of speech, once per session)
 * the phone gets silence while the other side speaks (not during Siri's short chimes); then both may talk at once.
 * --clock 1 sends the one ioctl AppVR sends before it records (_IO('t', 27): the codec clock for 16/48 kHz).
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

int cp_aead_decrypt(const uint8_t key[32], const uint8_t nonce[12], const uint8_t *aad, uint32_t aad_len,
                    const uint8_t *ct_tag, uint32_t ct_len, uint8_t *out);
void cp_aead_encrypt(const uint8_t key[32], const uint8_t nonce[12], const uint8_t *aad, uint32_t aad_len,
                     const uint8_t *pt, uint32_t pt_len, uint8_t *out);

#include "cpdsp.h"
#include "cperr.h"
#include "cplevel.h"

#define RATE 16000
#define FRAME 320                       /* 20 ms, one packet to the phone */
#define BLOCK 160                       /* 10 ms to the player */
#define UP 3                            /* the player gets 48 kHz: no guess of its own between the samples */
#define UP_TAPS 16                      /* per output sample */
#define MIC_CHUNK 1024                  /* frames the driver hands over at once */
#define MIC_DROP (3 * MIC_CHUNK)        /* the factory throws the first 3 reads away */
#define RING RATE                       /* 1 s */
#define DOWN_TARGET (RATE * 60 / 1000)
#define MIC_START (MIC_CHUNK + FRAME)   /* gathered before the first packet: the driver delivers 64 ms at a time */
#define MIC_MAX (3 * MIC_CHUNK + FRAME) /* more than this waiting: the oldest 20 ms go */
#define PIPE_BYTES 4096
#define OUT_DELAY_MS 250                /* pipe + aplay's buffer: when a block written now has been heard */
#define LOUD_RMS 150.0f                 /* sound worth muting the microphone for */
#define SPEECH_MS 900                   /* chimes are shorter than this */
#define CALL_MS 60                      /* a person hears every bit of an echo */
#define PAUSE_MS 400                    /* a pause in Siri's speech */
#define CLOCK_16K 0x741b                /* _IO('t', 27), DHAVN_TTS_CLOCK_12288HZ: the only one ever sent */

#ifndef F_SETPIPE_SZ
#define F_SETPIPE_SZ 1031
#endif

static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static const char *player_cmd, *recorder_cmd, *mic_status;
static int use_clock, duplex, no_dsp, use_aec = 1;
static uint32_t ssrc;

static int64_t mono_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...)
{
    static pthread_mutex_t say_mu = PTHREAD_MUTEX_INITIALIZER;
    va_list ap;
    pthread_mutex_lock(&say_mu);
    va_start(ap, fmt);
    vfprintf(stdout, fmt, ap);
    va_end(ap);
    fputc('\n', stdout);
    fflush(stdout);
    pthread_mutex_unlock(&say_mu);
}

/* ------------------------------------------------------------------ rings of mono samples (mu held) */
typedef struct {
    int16_t b[RING];
    unsigned rd, fill;
} ring_t;

static void ring_put(ring_t *r, const int16_t *s, unsigned n)       /* s NULL = silence; full: the oldest go */
{
    for (unsigned i = 0; i < n; i++) {
        if (r->fill == RING) {
            r->rd = (r->rd + 1) % RING;
            r->fill--;
        }
        r->b[(r->rd + r->fill) % RING] = s ? s[i] : 0;
        r->fill++;
    }
}

static unsigned ring_get(ring_t *r, int16_t *s, unsigned n)         /* s NULL = thrown away */
{
    if (n > r->fill)
        n = r->fill;
    for (unsigned i = 0; i < n; i++)
        if (s)
            s[i] = r->b[(r->rd + i) % RING];
    r->rd = (r->rd + n) % RING;
    r->fill -= n;
    return n;
}

/* ------------------------------------------------------------------ state */
static ring_t down, mic;
static ring_t far;                      /* what the speakers were given, for the echo canceller; the sender takes it */
static int call;                        /* people, not Siri */
static cpdsp_info_t aec_now;
static int gen;                         /* of the phone's stream: its threads end when it moves on */
static int stream_on;
static int sock = -1;
static struct sockaddr_in6 phone;
static uint8_t key_out[32], key_in[32];
/* the phone's microphone stream */
static uint64_t tx_counter;             /* never restarted for a key already used */
static uint16_t tx_seq;
static uint32_t tx_ts;
/* the phone's sound */
static int have_ts, primed;
static uint32_t next_ts;
static uint16_t last_seq;
static int64_t got_ms;
/* is Siri speaking? (times are when the sound is heard) */
static int64_t loud_from, loud_to;
static float level = 1.0f;
/* the two device processes */
static int want_dev, player_run, rec_run;
static int mic_live;                    /* samples are coming */
static unsigned long pkts, bad, lost, late, under, sent, muted, mic_under, mic_skip, send_err;
static float mic_rms, mic_gain = 1.0f, mic_peak, chan_rms[2];
static const char *mic_form = "none";

/* ------------------------------------------------------------------ from the phone */
static void packet(const uint8_t *p, unsigned n)
{
    uint8_t pt[2048], nonce[12] = { 0 };
    int16_t s[1024];
    if (n < 12 + 16 + 8 + 2 || n - 36 > sizeof pt) {
        bad++;
        return;
    }
    unsigned size = n - 36;
    memcpy(nonce + 4, p + n - 8, 8);
    if (cp_aead_decrypt(key_out, nonce, p + 4, 8, p + 12, size, pt) != 0) {
        bad++;
        return;
    }
    uint16_t seq = (uint16_t)((p[2] << 8) | p[3]);
    uint32_t ts = ((uint32_t)p[4] << 24) | ((uint32_t)p[5] << 16) | ((uint32_t)p[6] << 8) | p[7];
    unsigned frames = size / 2;
    if (have_ts) {
        int16_t ds = (int16_t)(seq - last_seq);
        if (ds <= 0 && ds > -200) {
            late++;
            return;
        }
        int32_t gap = (int32_t)(ts - next_ts);
        if (ds > 1) {
            lost += (unsigned)(ds - 1);
            if (gap > 0 && gap <= RATE / 10)
                ring_put(&down, NULL, (unsigned)gap);
        }
    }
    have_ts = 1;
    last_seq = seq;
    next_ts = ts + frames;
    pkts++;
    got_ms = mono_ms();
    for (unsigned i = 0; i < frames; i++)
        s[i] = (int16_t)((pt[2 * i] << 8) | pt[2 * i + 1]);
    if (down.fill + frames > RING / 2)          /* nobody plays: only the newest sound is worth keeping */
        ring_get(&down, NULL, down.fill > DOWN_TARGET ? down.fill - DOWN_TARGET : 0);
    ring_put(&down, s, frames);
}

typedef struct { int fd, gen; } rd_t;

static void *reader(void *arg)
{
    rd_t r = *(rd_t *)arg;
    uint8_t b[4096];
    free(arg);
    for (;;) {
        struct pollfd p = { r.fd, POLLIN, 0 };
        int k = poll(&p, 1, 200);
        ssize_t n = k > 0 ? recv(r.fd, b, sizeof b, MSG_DONTWAIT) : 0;
        pthread_mutex_lock(&mu);
        int mine = r.gen == gen;
        if (mine && n > 0)
            packet(b, (unsigned)n);
        if (!mine && sock == r.fd)
            sock = -1;
        pthread_mutex_unlock(&mu);
        if (!mine)
            break;
    }
    usleep(50000);                      /* the sender may hold the number for one more packet */
    close(r.fd);
    return NULL;
}

/* ------------------------------------------------------------------ to the phone */
static unsigned seal(const uint8_t key[32], uint16_t seq, uint32_t ts, uint32_t id, uint64_t counter, const uint8_t *pt,
                     unsigned n, uint8_t *out)
{
    uint8_t nonce[12] = { 0 };
    out[0] = 0x80;
    out[1] = 100;
    out[2] = (uint8_t)(seq >> 8);
    out[3] = (uint8_t)seq;
    for (int i = 0; i < 4; i++) {
        out[4 + i] = (uint8_t)(ts >> (24 - 8 * i));
        out[8 + i] = (uint8_t)(id >> (24 - 8 * i));
    }
    for (int i = 0; i < 8; i++)
        nonce[4 + i] = (uint8_t)(counter >> (8 * i));
    cp_aead_encrypt(key, nonce, out + 4, 8, pt, n, out + 12);
    memcpy(out + 12 + n + 16, nonce + 4, 8);
    return 12 + n + 16 + 8;
}

static float rms_of(const float *v, int n)
{
    float e = 0;
    for (int i = 0; i < n; i++)
        e += v[i] * v[i];
    return sqrtf(e / (float)n);
}

/* What the phone's recogniser gets: road rumble off (high-pass at 110 Hz, second order), quiet speech up. The gain
 * follows speech only (well over the noise floor), slowly, at most 18 dB. */
typedef struct {
    float x1, x2, y1, y2, noise, gain;
} dsp_t;

static void dsp_reset(dsp_t *d)
{
    memset(d, 0, sizeof *d);
    d->gain = 1.0f;
    d->noise = 200.0f;
}

static void dsp(dsp_t *d, const int16_t *in, int16_t *out)
{
    /* RBJ high-pass, f = 110 Hz, fs = 16 kHz, Q = 0.7071 */
    static const float b0 = 0.96991686f, b1 = -1.93983371f, a1 = -1.93892851f, a2 = 0.94073891f;
    float v[FRAME], peak = 0;
    for (int i = 0; i < FRAME; i++) {
        float x = (float)in[i];
        float y = b0 * x + b1 * d->x1 + b0 * d->x2 - a1 * d->y1 - a2 * d->y2 + 1e-9f;
        d->x2 = d->x1, d->x1 = x, d->y2 = d->y1, d->y1 = y;
        v[i] = y;
        if (fabsf(y) > peak)
            peak = fabsf(y);
    }
    float r = rms_of(v, FRAME);
    if (r < d->noise)
        d->noise += (r - d->noise) * 0.2f;
    else
        d->noise *= 1.004f;             /* up 1.7 dB a second: a louder road is learned, a sentence is not */
    if (d->noise < 2.0f)
        d->noise = 2.0f;
    float want = d->gain;
    if (r > 4.0f * d->noise && r > 40.0f) {
        want = 2600.0f / r;             /* about -22 dBFS */
        want = want < 1.0f ? 1.0f : want > 8.0f ? 8.0f : want;
    }
    float to = d->gain + (want - d->gain) * (want < d->gain ? 0.25f : 0.06f);
    if (peak * to > 30000.0f)
        to = 30000.0f / peak;
    for (int i = 0; i < FRAME; i++) {
        float y = v[i] * (d->gain + (to - d->gain) * (float)(i + 1) / FRAME);
        out[i] = (int16_t)(y > 32767.0f ? 32767 : y < -32768.0f ? -32768 : (int)lrintf(y));
    }
    d->gain = to < 0.1f ? 0.1f : to;
}

static int speaking(int64_t now)        /* mu held: Siri's voice is in the car now (its chimes do not count) */
{
    return !duplex && !aec_now.ready && loud_to && now < loud_to + 120 &&
           loud_to - loud_from > (call ? CALL_MS : SPEECH_MS);
}

/* The canceller outlives a stream: the next one in the same car starts with what this one learned. */
static cpdsp_t *aec;
static pthread_mutex_t aec_mu = PTHREAD_MUTEX_INITIALIZER;      /* the sender that has it */

static void aec_begin(void)
{
    pthread_mutex_lock(&aec_mu);
    if (!aec && use_aec && !(aec = cpdsp_new()))
        say("error echo canceller: memory");
    pthread_mutex_lock(&mu);
    far.rd = far.fill = 0;
    memset(&aec_now, 0, sizeof aec_now);
    int people = call;
    pthread_mutex_unlock(&mu);
    if (aec)
        cpdsp_restart(aec, people ? 15 : 8);    /* a recogniser takes road noise better than bent speech */
}

static void *sender(void *arg)
{
    int mygen = *(int *)arg;
    aec_begin();
    int64_t t0 = mono_ms(), due = t0;
    int go = 0;
    float fade = 1.0f;
    dsp_t d;
    free(arg);
    dsp_reset(&d);
    for (;;) {
        int64_t now = mono_ms();
        if (now < due) {
            usleep((useconds_t)(due - now) * 1000);
            continue;
        }
        if (now - due > 200)
            due = now;                  /* the machine stood still: no burst of old packets */
        int16_t raw[FRAME], s[FRAME], ref[FRAME];
        unsigned nref, skip = 0;
        uint8_t pcm[FRAME * 2], pk[FRAME * 2 + 36], key[32];
        pthread_mutex_lock(&mu);
        if (gen != mygen || sock < 0) {
            pthread_mutex_unlock(&mu);
            break;
        }
        if (mic.fill > MIC_MAX) {
            mic_skip++;
            skip = ring_get(&mic, NULL, FRAME);
            tx_ts += skip;
        }
        if (!go && mic.fill >= MIC_START)
            go = 1;
        int real = go && ring_get(&mic, raw, FRAME) == FRAME;
        if (go && !real) {
            go = 0;
            mic_under++;
        }
        if (!real && now - t0 < 500) {  /* the microphone is still opening: the stream may start a little later */
            pthread_mutex_unlock(&mu);
            due += 20;
            continue;
        }
        int mute = speaking(now);
        uint16_t seq = tx_seq++;
        uint32_t ts = tx_ts;
        uint64_t c = tx_counter++;
        struct sockaddr_in6 to = phone;
        int fd = sock;
        tx_ts += FRAME;
        memcpy(key, key_in, 32);
        if (mute)
            muted++;
        pthread_mutex_unlock(&mu);
        for (;;) {
            pthread_mutex_lock(&mu);
            nref = ring_get(&far, ref, FRAME);
            pthread_mutex_unlock(&mu);
            if (!nref)
                break;
            if (aec)
                cpdsp_far(aec, ref, (int)nref);
        }
        if (aec && skip)
            cpdsp_skip(aec, (int)skip);
        if (aec && real) {
            cpdsp_info_t i;
            memcpy(s, raw, sizeof s);
            cpdsp_near(aec, s, raw);
            cpdsp_info(aec, &i);
            if (i.ready != aec_now.ready || i.locked != aec_now.locked)
                say("echo %s delay %d gone %d", i.ready ? "cancelled" : i.locked ? "found" : "lost", i.delay_ms, i.erle_db);
            pthread_mutex_lock(&mu);
            aec_now = i;
            pthread_mutex_unlock(&mu);
        }
        if (!real)
            memset(s, 0, sizeof s);
        else if (no_dsp)
            memcpy(s, raw, sizeof s);
        else {
            dsp_t keep = d;
            dsp(&d, raw, s);
            if (mute)                   /* the gain must not learn from Siri's own voice */
                d.gain = keep.gain, d.noise = keep.noise;
        }
        float step = 1.0f / FRAME, sum = 0, peak = 0;
        for (int i = 0; i < FRAME; i++) {
            fade += mute ? -step : step;
            fade = fade < 0 ? 0 : fade > 1 ? 1 : fade;
            int v = (int)((float)s[i] * fade);
            sum += (float)v * (float)v;
            if (abs(v) > peak)
                peak = (float)abs(v);
            pcm[2 * i] = (uint8_t)((unsigned)v >> 8);
            pcm[2 * i + 1] = (uint8_t)v;
        }
        unsigned n = seal(key, seq, ts, ssrc, c, pcm, sizeof pcm, pk);
        ssize_t w = sendto(fd, pk, n, MSG_DONTWAIT, (struct sockaddr *)&to, sizeof to);
        pthread_mutex_lock(&mu);
        if (w == (ssize_t)n)
            sent++;
        else
            send_err++;
        if (real && !mute) {
            mic_rms = sqrtf(sum / FRAME);
            mic_gain = d.gain;
            if (peak > mic_peak)
                mic_peak = peak;
        }
        pthread_mutex_unlock(&mu);
        due += 20;
    }
    pthread_mutex_unlock(&aec_mu);
    return NULL;
}

/* ------------------------------------------------------------------ child processes */
static pid_t start_child(const char *cmd, int feed, int *fd)
{
    int p[2];
    if (pipe(p) < 0)
        return -1;
    int mine = feed ? p[1] : p[0], its = feed ? p[0] : p[1];
    fcntl(mine, F_SETFD, FD_CLOEXEC);
    if (feed)
        fcntl(mine, F_SETPIPE_SZ, PIPE_BYTES);
    int err = cperr_open();
    pid_t pid = fork();
    if (pid == 0) {
        int nul = open("/dev/null", O_RDWR);
        dup2(its, feed ? 0 : 1);
        if (nul >= 0)
            dup2(nul, feed ? 1 : 0);
        if (err >= 0 || nul >= 0)
            dup2(err >= 0 ? err : nul, 2);
        for (int i = 3; i < 256; i++)
            close(i);
        signal(SIGPIPE, SIG_DFL);
        execl("/bin/sh", "sh", "-c", cmd, (char *)NULL);
        _exit(127);
    }
    close(its);
    if (err >= 0)
        close(err);
    if (pid < 0) {
        close(mine);
        return -1;
    }
    *fd = mine;
    return pid;
}

static int wait_child(pid_t pid, int ms)
{
    int st = 0;
    for (int t = 0; t < ms; t += 10) {
        if (waitpid(pid, &st, WNOHANG) == pid)
            return WIFEXITED(st) ? WEXITSTATUS(st) : 128 + WTERMSIG(st);
        usleep(10000);
    }
    return -1;
}

/* ------------------------------------------------------------------ the car's microphone */
/* Two forms are known: plain 16-bit samples (what AppVR takes them for), and the low 14 bits signed with bit 15
 * always 0 and bit 14 noise (Excursion 27, recorded in mono). Told apart by the sign bit: speech and noise alike
 * have negative samples within a few milliseconds. */
static int looks_14(const uint16_t *v, int n, int step)
{
    int neg = 0, b13 = 0, nz = 0;
    for (int i = 0; i < n; i += step) {
        nz += v[i] != 0;
        neg += (v[i] & 0x8000) != 0;
        b13 += (v[i] & 0x2000) != 0;
    }
    return nz > 200 && neg == 0 && b13 * 20 > nz;
}

static int16_t from_14(uint16_t v)      /* to full scale: 14 bits are 12 dB down */
{
    int x = v & 0x3FFF;
    return (int16_t)((x >= 0x2000 ? x - 0x4000 : x) * 4);
}

static int still(const uint16_t *v, int n)
{
    for (int i = 2; i < n; i += 2)
        if (v[i] != v[0])
            return 0;
    return 1;
}

static void clock_16k(void)
{
    if (!use_clock)
        return;
    int fd = open("/dev/gpio_ctl", O_RDWR | O_CLOEXEC);
    int r = fd < 0 ? -1 : ioctl(fd, CLOCK_16K);
    if (r < 0)
        say("error clock: %s", strerror(errno));
    if (fd >= 0)
        close(fd);
}

/* AppVR may still be closing it. An unreadable file is no reason to wait. */
static int mic_free(void)
{
    char b[64];
    for (int t = 0; t < 1500 && mic_status; t += 50) {
        int fd = open(mic_status, O_RDONLY | O_CLOEXEC);
        ssize_t n = fd < 0 ? 0 : read(fd, b, sizeof b - 1);
        if (fd >= 0)
            close(fd);
        if (n <= 0 || !strncmp(b, "closed", 6))
            return 1;
        usleep(50000);
    }
    return !mic_status;
}

static int want(void)
{
    pthread_mutex_lock(&mu);
    int w = want_dev;
    pthread_mutex_unlock(&mu);
    return w;
}

static int record_once(void)            /* 1 = it was told to stop, 0 = it failed */
{
    uint16_t v[MIC_CHUNK * 2];
    int told_to = 0;
    int fd = -1, form = -1, ch = 0, told = 0;
    long seen = 0;
    size_t have = 0;
    pid_t pid = -1;
    if (!mic_free())
        say("error mic in use");
    else {
        clock_16k();
        pid = start_child(recorder_cmd, 0, &fd);
    }
    if (pid > 0) {
        say("mic start");
        fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
        int64_t last = mono_ms();
        for (;;) {
            if (!want()) {
                told_to = 1;
                break;
            }
            struct pollfd p = { fd, POLLIN, 0 };
            int k = poll(&p, 1, 100);
            ssize_t n = k > 0 ? read(fd, (uint8_t *)v + have, sizeof v - have) : -1;
            if (n == 0)
                break;
            if (n < 0) {
                if (!told && mono_ms() - last > 1500) {
                    told = 1;
                    say("error mic gives nothing");
                }
                continue;
            }
            last = mono_ms();
            have += (size_t)n;
            if (have < sizeof v)
                continue;
            have = 0;
            seen += MIC_CHUNK;
            if (form <= 0 && looks_14(v + ch, MIC_CHUNK * 2 - ch, 2))
                form = 1;
            else if (seen <= MIC_DROP) {
                if (ch == 0 && still(v, MIC_CHUNK * 2) && !still(v + 1, MIC_CHUNK * 2 - 1))
                    ch = 1;             /* only the right channel has a signal */
                else if (ch == 1 && !still(v, MIC_CHUNK * 2))
                    ch = 0;
            }
            float e[2] = { 0, 0 };
            int16_t s[MIC_CHUNK];
            for (int i = 0; i < MIC_CHUNK; i++)
                for (int c = 0; c < 2; c++) {
                    int16_t x = form == 1 ? from_14(v[2 * i + c]) : (int16_t)v[2 * i + c];
                    e[c] += (float)x * (float)x;
                    if (c == ch)
                        s[i] = x;
                }
            if (seen == MIC_DROP)
                say("mic ok %s %s", form == 1 ? "14bit" : "16bit", ch ? "right" : "left");
            pthread_mutex_lock(&mu);
            chan_rms[0] = sqrtf(e[0] / MIC_CHUNK);
            chan_rms[1] = sqrtf(e[1] / MIC_CHUNK);
            mic_form = form == 1 ? "14bit" : "16bit";
            if (seen > MIC_DROP) {
                mic_live = 1;
                if (!stream_on && mic.fill > MIC_CHUNK)
                    ring_get(&mic, NULL, mic.fill - MIC_CHUNK);     /* before the phone listens: only the newest */
                ring_put(&mic, s, MIC_CHUNK);
            }
            pthread_mutex_unlock(&mu);
        }
        close(fd);
        kill(pid, SIGTERM);             /* arecord closes the device */
        int rc = wait_child(pid, 700);
        if (rc < 0) {
            kill(pid, SIGKILL);
            rc = wait_child(pid, 300) < 0 ? -1 : 137;
        }
        say("mic end %d", rc);
    } else {
        say("mic end 126");
    }
    pthread_mutex_lock(&mu);
    mic_live = 0;
    mic.rd = mic.fill = 0;
    pthread_mutex_unlock(&mu);
    return told_to;
}

/* A device thread ends when nobody wants it, or on a failure. Wanted again while it was closing: it goes on. */
static int again(int told_to, int *run)
{
    pthread_mutex_lock(&mu);
    int more = told_to && want_dev;
    if (!more)
        *run = 0;
    pthread_mutex_unlock(&mu);
    return more;
}

static void *recorder(void *arg)
{
    (void)arg;
    while (again(record_once(), &rec_run))
        ;
    return NULL;
}

/* ------------------------------------------------------------------ the car's speakers */
static int write_all(int fd, const void *b, size_t n)
{
    const uint8_t *p = b;
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w < 0 && errno == EINTR)
            continue;
        if (w <= 0)
            return -1;
        p += w;
        n -= (size_t)w;
    }
    return 0;
}

/* 16 kHz mono -> 48 kHz stereo: a windowed sinc cut at 7.4 kHz, 16 taps for each of the three places */
typedef struct {
    float c[UP][UP_TAPS], z[UP_TAPS];
} up_t;

static void up_init(up_t *u)
{
    memset(u, 0, sizeof *u);
    for (int p = 0; p < UP; p++) {
        float sum = 0;
        for (int k = 0; k < UP_TAPS; k++) {
            float x = (float)(k * UP + p) - (UP * UP_TAPS - 1) / 2.0f;
            float a = 3.14159265f * x * 2.0f * 7400.0f / (RATE * UP);
            float w = 0.5f + 0.5f * cosf(2.0f * 3.14159265f * x / (UP * UP_TAPS));
            sum += u->c[p][k] = (fabsf(a) < 1e-6f ? 1.0f : sinf(a) / a) * w;
        }
        for (int k = 0; k < UP_TAPS; k++)
            u->c[p][k] /= sum;
    }
}

static void up_run(up_t *u, const int16_t *in, int n, int16_t *out)
{
    for (int i = 0; i < n; i++) {
        memmove(u->z + 1, u->z, sizeof u->z - sizeof u->z[0]);
        u->z[0] = (float)in[i];
        for (int p = 0; p < UP; p++) {
            float y = 0;
            for (int k = 0; k < UP_TAPS; k++)
                y += u->c[p][k] * u->z[k];
            int v = y > 32767.0f ? 32767 : y < -32768.0f ? -32768 : (int)lrintf(y);
            *out++ = (int16_t)v;
            *out++ = (int16_t)v;
        }
    }
}

static int play_once(void)
{
    int fd = -1, broke = 0, told_to = 0;
    int16_t wide[BLOCK * UP * 2];
    up_t u;
    up_init(&u);
    float avg = 0;
    pid_t pid = start_child(player_cmd, 1, &fd);
    if (pid > 0)
        say("player start");
    while (pid > 0) {
        int16_t s[BLOCK + 1];
        float e = 0;
        memset(s, 0, sizeof s);
        pthread_mutex_lock(&mu);
        if (!want_dev && !down.fill) {
            told_to = 1;
            pthread_mutex_unlock(&mu);
            break;
        }
        if (!primed && (down.fill >= DOWN_TARGET || (!stream_on && down.fill))) {
            primed = 1;
            avg = (float)down.fill;
        }
        if (primed) {
            avg += ((float)down.fill - avg) / 32;
            /* the phone's clock and the car's drift apart: one sample dropped or doubled now and then */
            unsigned eat = BLOCK;
            if (stream_on && avg > DOWN_TARGET * 1.6f)
                eat = BLOCK + 1;
            else if (stream_on && avg < DOWN_TARGET * 0.5f)
                eat = BLOCK - 1;
            unsigned n = ring_get(&down, s, eat);
            if (n == BLOCK - 1 && eat == n)
                s[BLOCK - 1] = s[BLOCK - 2];
            if (n < eat) {
                primed = 0;
                under += stream_on;
            }
        }
        level_run(s, BLOCK, level);     /* before the echo canceller is told what the speakers say */
        for (int i = 0; i < BLOCK; i++)
            e += (float)s[i] * (float)s[i];
        if (e > LOUD_RMS * LOUD_RMS * BLOCK) {
            int64_t heard = mono_ms() + OUT_DELAY_MS;
            if (!loud_to || heard - loud_to > PAUSE_MS)
                loud_from = heard;
            loud_to = heard;
        }
        ring_put(&far, s, BLOCK);
        pthread_mutex_unlock(&mu);
        up_run(&u, s, BLOCK, wide);
        if (write_all(fd, wide, sizeof wide) < 0) {
            broke = 1;
            break;
        }
    }
    if (pid > 0) {
        close(fd);
        int rc = wait_child(pid, broke ? 300 : 2500);
        if (rc < 0) {
            kill(pid, SIGKILL);
            rc = wait_child(pid, 200) < 0 ? -1 : 137;
        }
        say("player end %d", broke && rc == 0 ? 1 : rc);
    } else {
        say("player end 126");
    }
    return told_to;
}

static void *speaker(void *arg)
{
    (void)arg;
    while (again(play_once(), &player_run))
        ;
    return NULL;
}

/* ------------------------------------------------------------------ commands */
static int spawn(void *(*f)(void *), void *arg)
{
    pthread_t t;
    if (pthread_create(&t, NULL, f, arg) != 0)
        return -1;
    pthread_detach(t);
    return 0;
}

static void devices(void)
{
    pthread_mutex_lock(&mu);
    if (!want_dev) {
        loud_from = loud_to = 0;
        mic_peak = 0;
        want_dev = 1;
    }
    if (!player_run)
        player_run = spawn(speaker, NULL) == 0;
    if (!rec_run)
        rec_run = spawn(recorder, NULL) == 0;
    pthread_mutex_unlock(&mu);
}

static int hexkey(const char *h, uint8_t out[32])
{
    if (!h || strlen(h) != 64)
        return -1;
    for (int i = 0; i < 32; i++) {
        unsigned v;
        if (sscanf(h + 2 * i, "%2x", &v) != 1)
            return -1;
        out[i] = (uint8_t)v;
    }
    return 0;
}

static void close_stream(void)
{
    pthread_mutex_lock(&mu);
    gen++;                              /* the reader closes the socket, the sender ends */
    stream_on = 0;
    want_dev = 0;                       /* the microphone now, the speaker when the ring is empty */
    pthread_mutex_unlock(&mu);
}

static void open_stream(const char *ko, const char *ki, const char *addr, const char *scope, const char *port,
                        int people)
{
    uint8_t o[32], in[32];
    struct sockaddr_in6 a, to;
    socklen_t al = sizeof a;
    int off = 0, buf = 128 * 1024;
    memset(&to, 0, sizeof to);
    to.sin6_family = AF_INET6;
    if (hexkey(ko, o) < 0 || hexkey(ki, in) < 0 || !addr || !scope || !port ||
        inet_pton(AF_INET6, addr, &to.sin6_addr) != 1 || atoi(port) < 1 || atoi(port) > 65535) {
        say("error open: bad arguments");
        return;
    }
    to.sin6_scope_id = (uint32_t)strtoul(scope, NULL, 10);
    to.sin6_port = htons((uint16_t)atoi(port));
    int fd = socket(AF_INET6, SOCK_DGRAM, 0);
    memset(&a, 0, sizeof a);
    a.sin6_family = AF_INET6;
    if (fd >= 0) {
        setsockopt(fd, IPPROTO_IPV6, IPV6_V6ONLY, &off, sizeof off);
        setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buf, sizeof buf);
        fcntl(fd, F_SETFD, FD_CLOEXEC);
    }
    rd_t *r = malloc(sizeof *r);
    int *g = malloc(sizeof *g);
    if (fd < 0 || !r || !g || bind(fd, (struct sockaddr *)&a, sizeof a) < 0 ||
        getsockname(fd, (struct sockaddr *)&a, &al) < 0) {
        say("error open: %s", strerror(errno));
        if (fd >= 0)
            close(fd);
        free(r);
        free(g);
        return;
    }
    pthread_mutex_lock(&mu);
    r->gen = *g = ++gen;
    r->fd = sock = fd;
    phone = to;
    memcpy(key_out, o, 32);
    if (memcmp(key_in, in, 32) != 0) {
        memcpy(key_in, in, 32);
        tx_counter = 0;
    }
    tx_seq = 0;
    tx_ts = 0;
    call = people;
    have_ts = primed = 0;
    down.rd = down.fill = 0;
    stream_on = 1;
    pthread_mutex_unlock(&mu);
    int e1 = spawn(reader, r);
    int e2 = spawn(sender, g);
    if (e1 < 0 || e2 < 0) {
        say("error open: threads");
        close_stream();
        return;
    }
    say("port %d", ntohs(a.sin6_port)); /* the answer first: the phone waits for it */
    devices();
}

static void *stats(void *arg)
{
    (void)arg;
    for (;;) {
        sleep(1);
        pthread_mutex_lock(&mu);
        int64_t now = mono_ms();
        char b[520];
        int on = player_run || rec_run || stream_on;
        snprintf(b, sizeof b, "st stream=%d mic=%d form=%s left=%d right=%d out_rms=%d out_peak=%d gain=%d%% sent=%lu "
                 "senderr=%lu muted=%lu m_under=%lu m_skip=%lu got=%ld pkts=%lu bad=%lu lost=%lu late=%lu under=%lu talk=%d "
                 "call=%d echo=%s delay=%d gone=%d leak=%d",
                 stream_on, mic_live, mic_form, (int)chan_rms[0], (int)chan_rms[1], (int)mic_rms, (int)mic_peak,
                 (int)(mic_gain * 100), sent, send_err, muted, mic_under, mic_skip,
                 got_ms ? (long)(now - got_ms) : -1L, pkts, bad, lost, late, under, speaking(now), call,
                 !use_aec ? "off" : aec_now.ready ? "cancelled" : aec_now.locked ? "found" : "unknown", aec_now.delay_ms,
                 aec_now.erle_db, aec_now.leak);
        pthread_mutex_unlock(&mu);
        if (on)
            say("%s", b);
    }
    return NULL;
}

static int vector(void)                 /* against steelbrain-carplay's test vector (MIT), rtp.rs MIC_0 */
{
    uint8_t k[32], out[128];
    for (int i = 0; i < 32; i++)
        k[i] = (uint8_t)(0x30 + i);
    unsigned n = seal(k, 0xFFFF, 480, 0xDEADBEEFu, 0, (const uint8_t *)"pcm samples", 11, out);
    for (unsigned i = 0; i < n; i++)
        printf("%02x", out[i]);
    printf("\n");
    return 0;
}

int main(int argc, char **argv)
{
    char line[512];
    int fd = open("/dev/urandom", O_RDONLY);
    if (fd < 0 || read(fd, &ssrc, sizeof ssrc) != (ssize_t)sizeof ssrc)
        ssrc = (uint32_t)time(NULL) ^ (uint32_t)getpid();
    if (fd >= 0)
        close(fd);
    for (int i = 1; i < argc; i++) {
        const char *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(argv[i], "--version")) {
            puts("cpsiri 2");
            return 0;
        } else if (!strcmp(argv[i], "--vector"))
            return vector();
        else if (!strcmp(argv[i], "--no-dsp"))
            no_dsp = 1;
        else if (!strcmp(argv[i], "--player") && v)
            player_cmd = v, i++;
        else if (!strcmp(argv[i], "--recorder") && v)
            recorder_cmd = v, i++;
        else if (!strcmp(argv[i], "--mic-status") && v)
            mic_status = v, i++;
        else if (!strcmp(argv[i], "--clock") && v)
            use_clock = atoi(v) == 1, i++;
        else if (!strcmp(argv[i], "--duplex") && v)
            duplex = atoi(v) == 1, i++;
        else if (!strcmp(argv[i], "--aec") && v)
            use_aec = atoi(v) == 1, i++;
        else {
            fprintf(stderr, "cpsiri: bad argument %s\n", argv[i]);
            return 2;
        }
    }
    if (!player_cmd || !recorder_cmd) {
        fprintf(stderr, "cpsiri: need --player and --recorder\n");
        return 2;
    }
    signal(SIGPIPE, SIG_IGN);
    setpriority(PRIO_PROCESS, 0, -10);
    if (spawn(stats, NULL) < 0)
        return 2;
    while (fgets(line, sizeof line, stdin)) {
        char *sv = NULL, *w[8] = { NULL };
        int n = 0;
        for (char *t = strtok_r(line, " \t\r\n", &sv); t && n < 8; t = strtok_r(NULL, " \t\r\n", &sv))
            w[n++] = t;
        if (!n)
            continue;
        if (!strcmp(w[0], "arm"))
            devices();
        else if (!strcmp(w[0], "open") && (n == 6 || (n == 7 && !strcmp(w[6], "call"))))
            open_stream(w[1], w[2], w[3], w[4], w[5], n == 7);
        else if (!strcmp(w[0], "listen")) {
            pthread_mutex_lock(&mu);
            loud_from = loud_to = 0;
            pthread_mutex_unlock(&mu);
        } else if (!strcmp(w[0], "level") && n == 2) {
            pthread_mutex_lock(&mu);
            level = level_of(atoi(w[1]));
            pthread_mutex_unlock(&mu);
        } else if (!strcmp(w[0], "close"))
            close_stream();
        else if (!strcmp(w[0], "quit"))
            break;
        else
            say("error bad command %s", w[0]);
    }
    close_stream();
    pthread_mutex_lock(&mu);
    down.rd = down.fill = 0;
    pthread_mutex_unlock(&mu);
    for (int i = 0; i < 300; i++) {     /* a device stuck in the driver is left behind */
        pthread_mutex_lock(&mu);
        int busy = player_run || rec_run;
        pthread_mutex_unlock(&mu);
        if (!busy)
            break;
        usleep(10000);
    }
    _exit(0);
}
