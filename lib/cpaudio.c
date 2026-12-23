/* cpaudio: CarPlay music and spoken directions, mixed into one 48 kHz stereo stream (spec 80 section 11).
 *
 * The Python receiver answers the phone's SETUP; the sound itself never enters Python. This process owns the
 * UDP ports of the phone's audio streams, decrypts the packets, mixes the two lanes and writes S16_LE to a
 * player (aplay on hw:0,1) through a pipe. The sound card is the clock: the mixer blocks in write().
 *
 *   packet = [RTP 12][ciphertext][tag 16][nonce 8 LE], ChaCha20-Poly1305, AAD = RTP bytes 4..12, payload PCM
 *   S16_BE 48 kHz stereo (car, 11 of 11 recorded streams, 2026-11-27 and 2026-12-16)
 *
 *   cpaudio --player 'aplay ...' [--voice-player 'aplay ...'] [--target-ms N]
 *   cpaudio --version
 *
 * stdin, one command per line (its end = quit):
 *   open media|voice HEX64     a new stream for that lane (replaces the old one)  -> "port media|voice N"
 *   close media|voice          the phone tore the stream down
 *   duck DB100 MS              music to DB100/100 dB within MS (the phone's duckAudio)
 *   unduck MS
 *   play 1|2|0                 1 = start the player and send sound; 2 = only the voice, through the voice player
 *                              (over the car's own source); 0 = fade out, end the player
 *   vmute 1|0                  spoken directions are not heard and not reported (the driver switched them off)
 *   chime 1|0                  two short notes in the voice lane, up or down
 *   quit
 * stdout, one event per line:
 *   port LANE N | error TEXT | audible LANE | quiet voice | player start | player ready | player end RC
 *   st KEY=VALUE ...           once a second
 *
 * Nothing is played before "play 1": the caller takes the car's audio source first. Without it packets are
 * still read (so the phone never blocks) and checked for sound ("audible media" is what asks for the source).
 * A direction that has to wait for the car's channel is kept from its first word; waiting music is not.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

int cp_aead_decrypt(const uint8_t key[32], const uint8_t nonce[12], const uint8_t *aad, uint32_t aad_len,
                    const uint8_t *ct_tag, uint32_t ct_len, uint8_t *out);

#include "cperr.h"

#define RATE 48000
#define BLOCK 480                       /* 10 ms */
#define RING (3 * RATE)                 /* 3 s per lane: a direction waits for the car's channel */
#define GAP_MAX (RATE / 10)             /* a hole in the phone's timestamps is filled up to 100 ms */
#define AUDIBLE 48                      /* peak of a sample that counts as sound */
#define VOICE_QUIET_MS 700              /* a spoken direction is over */
#define DUCK_STUCK_MS 10000             /* no unduck and no voice for this long: music back up */
#define PIPE_BYTES 4096                 /* the pipe to the player holds 21 ms, not the default 341 */

#ifndef F_SETPIPE_SZ
#define F_SETPIPE_SZ 1031
#endif

typedef struct {
    const char *name;
    int fd;                             /* -1 = closed */
    uint8_t key[32];
    int gen;                            /* a reader thread ends when its generation is over */
    int16_t *ring;                      /* RING frames, stereo */
    unsigned rd, fill;                  /* frames */
    int primed;                         /* the lane has reached its target once and plays */
    int have_ts;
    uint32_t next_ts;
    uint16_t seq;
    int64_t heard_ms;                   /* last audible packet */
    int64_t got_ms;                     /* last packet */
    int told;                           /* "audible" said for this stretch of sound */
    int64_t avg;                        /* smoothed fill, frames * 256 */
    unsigned long pkts, bad, late, lost, under, over, slips;
} lane_t;

static int16_t rings[2][RING * 2];
static lane_t L[2] = { { .name = "media", .fd = -1, .ring = rings[0] }, { .name = "voice", .fd = -1, .ring = rings[1] } };
enum { MEDIA, VOICE };
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
static int want_play, quitting, mixer_done;
static int target = RATE * 80 / 1000;
static const char *player_cmd, *voice_cmd;
static int vmute;
/* gains are Q15; ramps advance once per frame */
static int32_t duck_gain = 32768, duck_to = 32768, duck_step = 1;
static int64_t duck_ms;
static int player_on;

static int64_t mono_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static pthread_mutex_t say_mu = PTHREAD_MUTEX_INITIALIZER;
static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...)
{
    va_list ap;
    pthread_mutex_lock(&say_mu);
    va_start(ap, fmt);
    vfprintf(stdout, fmt, ap);
    va_end(ap);
    fputc('\n', stdout);
    fflush(stdout);
    pthread_mutex_unlock(&say_mu);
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

/* ------------------------------------------------------------------ the lanes (mu held) */
static void lane_reset(lane_t *l)
{
    l->rd = l->fill = 0;
    l->primed = l->have_ts = l->told = 0;
    l->heard_ms = l->got_ms = 0;
    l->avg = 0;
}

static void lane_keep(lane_t *l, unsigned keep)         /* only the newest frames */
{
    if (l->fill > keep) {
        l->rd = (l->rd + l->fill - keep) % RING;
        l->fill = keep;
    }
}

static void lane_put(lane_t *l, const uint8_t *be, unsigned frames)
{
    if (l->fill + frames > RING) {      /* nobody plays, or far too slow */
        lane_keep(l, (unsigned)target);
        l->over++;
    }
    unsigned w = (l->rd + l->fill) % RING;
    for (unsigned i = 0; i < frames; i++) {
        if (be) {
            l->ring[2 * w] = (int16_t)((be[4 * i] << 8) | be[4 * i + 1]);
            l->ring[2 * w + 1] = (int16_t)((be[4 * i + 2] << 8) | be[4 * i + 3]);
        } else {
            l->ring[2 * w] = l->ring[2 * w + 1] = 0;
        }
        w = w + 1 == RING ? 0 : w + 1;
    }
    l->fill += frames;
}

static void packet(lane_t *l, const uint8_t *p, unsigned n)
{
    uint8_t pt[2048], nonce[12] = { 0 };
    if (n < 12 + 16 + 8 + 4 || n - 36 > sizeof pt) {
        l->bad++;
        return;
    }
    unsigned size = n - 36;
    memcpy(nonce + 4, p + n - 8, 8);
    if (cp_aead_decrypt(l->key, nonce, p + 4, 8, p + 12, size, pt) != 0) {
        l->bad++;
        return;
    }
    l->pkts++;
    l->got_ms = mono_ms();
    uint16_t seq = (uint16_t)((p[2] << 8) | p[3]);
    uint32_t ts = ((uint32_t)p[4] << 24) | ((uint32_t)p[5] << 16) | ((uint32_t)p[6] << 8) | p[7];
    unsigned frames = size / 4;
    if (l->have_ts) {
        int16_t ds = (int16_t)(seq - l->seq);
        if (ds <= 0 && ds > -200) {     /* a repeat, or out of order: its place has been played */
            l->late++;
            return;
        }
        int32_t gap = (int32_t)(ts - l->next_ts);
        if (gap > 0 && ds > 1) {        /* packets lost: keep the time right with silence */
            l->lost += (unsigned)(ds - 1);
            if (gap <= GAP_MAX && l->fill + (unsigned)gap + frames <= RING)
                lane_put(l, NULL, (unsigned)gap);
        }
    }
    l->have_ts = 1;
    l->seq = seq;
    l->next_ts = ts + frames;
    int loud = 0;
    for (unsigned i = 0; i < frames * 2 && !loud; i++) {
        int v = (int16_t)((pt[2 * i] << 8) | pt[2 * i + 1]);
        loud = v > AUDIBLE || v < -AUDIBLE;
    }
    if (l == &L[VOICE] && vmute) {
        lane_put(l, NULL, frames);
        return;
    }
    if (loud) {
        if (l->told && l->got_ms - l->heard_ms > 1000)
            l->told = 0;                /* sound again after a pause */
        l->heard_ms = l->got_ms;
        if (!l->told) {
            l->told = 1;
            if (l == &L[VOICE] && !l->primed)
                lane_keep(l, RATE / 50);        /* the silence before the first word */
            say("audible %s", l->name);
        }
    }
    lane_put(l, pt, frames);
}

typedef struct { lane_t *l; int fd, gen; } rd_t;

static void *reader(void *arg)
{
    rd_t r = *(rd_t *)arg;
    uint8_t b[4096];
    free(arg);
    for (;;) {
        struct pollfd p = { r.fd, POLLIN, 0 };
        int k = poll(&p, 1, 300);
        ssize_t n = k > 0 ? recv(r.fd, b, sizeof b, MSG_DONTWAIT) : 0;
        pthread_mutex_lock(&mu);
        int mine = r.l->gen == r.gen && !quitting;
        if (mine && n > 0)
            packet(r.l, b, (unsigned)n);
        pthread_mutex_unlock(&mu);
        if (!mine)
            break;
    }
    close(r.fd);
    return NULL;
}

static void lane_close(lane_t *l)
{
    pthread_mutex_lock(&mu);
    l->gen++;                           /* the reader closes its own socket */
    l->fd = -1;
    pthread_mutex_unlock(&mu);          /* what is buffered still plays out */
}

static void lane_open(lane_t *l, const char *hex)
{
    uint8_t key[32];
    struct sockaddr_in6 a;
    socklen_t al = sizeof a;
    int off = 0, buf = 256 * 1024;
    if (hexkey(hex, key) < 0) {
        say("error open %s: bad key", l->name);
        return;
    }
    int fd = socket(AF_INET6, SOCK_DGRAM, 0);
    memset(&a, 0, sizeof a);
    a.sin6_family = AF_INET6;
    if (fd >= 0) {
        setsockopt(fd, IPPROTO_IPV6, IPV6_V6ONLY, &off, sizeof off);
        setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buf, sizeof buf);
        fcntl(fd, F_SETFD, FD_CLOEXEC);
    }
    if (fd < 0 || bind(fd, (struct sockaddr *)&a, sizeof a) < 0 || getsockname(fd, (struct sockaddr *)&a, &al) < 0) {
        say("error open %s: %s", l->name, strerror(errno));
        if (fd >= 0)
            close(fd);
        return;
    }
    rd_t *r = malloc(sizeof *r);
    if (!r) {
        close(fd);
        say("error open %s: memory", l->name);
        return;
    }
    pthread_mutex_lock(&mu);
    lane_reset(l);
    memcpy(l->key, key, 32);
    l->fd = fd;
    r->l = l;
    r->fd = fd;
    r->gen = ++l->gen;
    pthread_mutex_unlock(&mu);
    pthread_t t;
    if (pthread_create(&t, NULL, reader, r) != 0) {
        free(r);
        close(fd);
        lane_close(l);
        say("error open %s: thread", l->name);
        return;
    }
    pthread_detach(t);
    say("port %s %d", l->name, ntohs(a.sin6_port));
}

/* ------------------------------------------------------------------ the mixer */
/* One block of a lane; returns 1 when it gave sound. The phone's clock and the car's differ by a few frames a
 * second at most: one frame dropped or doubled per block, never a jump. */
static int lane_take(lane_t *l, int16_t *out)
{
    if (!l->primed) {
        if (l->fill < (unsigned)target && !(l->fd < 0 && l->fill))
            return 0;
        if (l == &L[MEDIA])
            lane_keep(l, (unsigned)target);     /* the wait for the source: start at the newest sound */
        l->primed = 1;
        l->avg = (int64_t)l->fill << 8;
    }
    l->avg += (((int64_t)l->fill << 8) - l->avg) / 32;
    int fill = (int)(l->avg >> 8), eat = BLOCK;
    if (l->fd >= 0 && fill > target + RATE / 50)
        eat = BLOCK + 1;
    else if (l->fd >= 0 && fill < target - RATE / 50)
        eat = BLOCK - 1;
    if (eat != BLOCK)
        l->slips++;
    unsigned have = l->fill < (unsigned)eat ? l->fill : (unsigned)eat;
    for (int i = 0; i < BLOCK; i++) {
        unsigned k = (unsigned)i < have ? (unsigned)i : (have ? have - 1 : 0);
        unsigned at = (l->rd + k) % RING;
        int ok = have && ((unsigned)i < have || eat < BLOCK);
        out[2 * i] = ok ? l->ring[2 * at] : 0;
        out[2 * i + 1] = ok ? l->ring[2 * at + 1] : 0;
    }
    l->rd = (l->rd + have) % RING;
    l->fill -= have;
    if (have < (unsigned)eat) {         /* ran dry: gather the target again before going on */
        l->primed = 0;
        if (l->fd >= 0)
            l->under++;
    }
    return 1;
}

static int16_t clip(int32_t v)
{
    return (int16_t)(v > 32767 ? 32767 : v < -32768 ? -32768 : v);
}

static void mix_block(int16_t *out, int32_t *fade, int fade_to, int mode)
{
    int16_t m[BLOCK * 2], v[BLOCK * 2];
    pthread_mutex_lock(&mu);
    int hm = mode == 1 && lane_take(&L[MEDIA], m), hv = lane_take(&L[VOICE], v);
    int64_t now = mono_ms(), quiet = L[VOICE].heard_ms > duck_ms ? L[VOICE].heard_ms : duck_ms;
    if (duck_to < 32768 && now - quiet > DUCK_STUCK_MS) {
        duck_to = 32768;
        duck_step = 32768 / (RATE / 2) + 1;
    }
    int32_t g = duck_gain, to = duck_to, step = duck_step;
    for (int i = 0; i < BLOCK; i++) {
        if (g < to)
            g = g + step > to ? to : g + step;
        else if (g > to)
            g = g - step < to ? to : g - step;
        if (*fade < fade_to)
            *fade += 64;                /* 512 frames, 11 ms: no click at the start and the end */
        else if (*fade > fade_to)
            *fade -= 64;
        for (int c = 0; c < 2; c++) {
            int32_t s = (hm ? (m[2 * i + c] * (g >> 1)) >> 14 : 0) + (hv ? v[2 * i + c] : 0);
            out[2 * i + c] = (int16_t)((clip(s) * (*fade >> 1)) >> 14);
        }
    }
    duck_gain = g;
    pthread_mutex_unlock(&mu);
}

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

static pid_t start_player(const char *cmd, int *fd)
{
    int p[2];
    if (pipe(p) < 0)
        return -1;
    fcntl(p[1], F_SETFD, FD_CLOEXEC);
    fcntl(p[1], F_SETPIPE_SZ, PIPE_BYTES);
    int err = cperr_open();
    pid_t pid = fork();
    if (pid == 0) {
        int nul = open("/dev/null", O_WRONLY);
        dup2(p[0], 0);
        if (nul >= 0)
            dup2(nul, 1);
        if (err >= 0 || nul >= 0)
            dup2(err >= 0 ? err : nul, 2);
        for (int i = 3; i < 256; i++)
            close(i);
        signal(SIGPIPE, SIG_DFL);
        execl("/bin/sh", "sh", "-c", cmd, (char *)NULL);
        _exit(127);
    }
    close(p[0]);
    if (err >= 0)
        close(err);
    if (pid < 0) {
        close(p[1]);
        return -1;
    }
    *fd = p[1];
    return pid;
}

/* The end of the player: its input is closed, it plays what it has; never waited on for long (an aplay stuck
 * in the driver cannot be killed, excursion 14). */
static int end_player(pid_t pid, int fd, int wait_ms)
{
    int st = 0;
    close(fd);
    for (int64_t end = mono_ms() + wait_ms; mono_ms() < end;) {
        if (waitpid(pid, &st, WNOHANG) == pid)
            return WIFEXITED(st) ? WEXITSTATUS(st) : 128 + WTERMSIG(st);
        usleep(10000);
    }
    kill(pid, SIGKILL);
    for (int64_t end = mono_ms() + 200; mono_ms() < end;) {
        if (waitpid(pid, &st, WNOHANG) == pid)
            return 137;
        usleep(10000);
    }
    return -1;
}

static void *mixer(void *arg)
{
    int16_t out[BLOCK * 2];
    (void)arg;
    for (;;) {
        pthread_mutex_lock(&mu);
        while (!want_play && !quitting)
            pthread_cond_wait(&cv, &mu);
        int q = quitting, mode = want_play;
        L[MEDIA].primed = L[VOICE].primed = 0;
        pthread_mutex_unlock(&mu);
        if (q)
            break;
        int fd = -1;
        pid_t pid = start_player(mode == 2 ? voice_cmd : player_cmd, &fd);
        if (pid < 0) {
            say("player end 126");
            pthread_mutex_lock(&mu);
            want_play = 0;
            pthread_mutex_unlock(&mu);
            continue;
        }
        say("player start");
        int32_t fade = 0;
        int64_t t0 = mono_ms();
        int ready = 0, broke = 0;
        for (;;) {
            pthread_mutex_lock(&mu);
            int go = want_play == mode && !quitting;
            pthread_mutex_unlock(&mu);
            if (!go && fade == 0)
                break;
            mix_block(out, &fade, go ? 32768 : 0, mode);
            if (write_all(fd, out, sizeof out) < 0) {
                broke = 1;              /* the player died (device busy, gone) */
                break;
            }
            if (!ready && mono_ms() - t0 > 300) {
                ready = 1;              /* it takes sound: the device is open */
                pthread_mutex_lock(&mu);
                player_on = 1;
                pthread_mutex_unlock(&mu);
                say("player ready");
            }
        }
        int rc = end_player(pid, fd, broke ? 300 : 1500);
        pthread_mutex_lock(&mu);
        player_on = 0;
        if (broke)
            want_play = 0;              /* the caller decides about another try */
        pthread_mutex_unlock(&mu);
        say("player end %d", broke && rc == 0 ? 1 : rc);
    }
    pthread_mutex_lock(&mu);
    mixer_done = 1;
    pthread_mutex_unlock(&mu);
    return NULL;
}

static void *stats(void *arg)
{
    (void)arg;
    for (unsigned n = 1;; n++) {
        usleep(100000);
        pthread_mutex_lock(&mu);
        int64_t now = mono_ms();
        int over = L[VOICE].told && now - L[VOICE].heard_ms > VOICE_QUIET_MS && L[VOICE].fill <= (unsigned)target * 2;
        if (over)
            L[VOICE].told = 0;
        pthread_mutex_unlock(&mu);
        if (over)
            say("quiet voice");
        if (n % 10)
            continue;
        pthread_mutex_lock(&mu);
        lane_t m = L[MEDIA], v = L[VOICE];
        int on = player_on, g = duck_gain;
        pthread_mutex_unlock(&mu);
#define AGO(t) ((t) ? (long)(now - (t)) : -1L)
        say("st on=%d gain=%d m_heard=%ld m_got=%ld m_fill=%u m_pkts=%lu m_bad=%lu m_lost=%lu m_late=%lu m_under=%lu "
            "m_over=%lu m_slip=%lu v_heard=%ld v_got=%ld v_fill=%u v_pkts=%lu v_bad=%lu v_lost=%lu v_under=%lu",
            on, g * 100 / 32768, AGO(m.heard_ms), AGO(m.got_ms), m.fill, m.pkts, m.bad, m.lost, m.late, m.under, m.over,
            m.slips, AGO(v.heard_ms), AGO(v.got_ms), v.fill, v.pkts, v.bad, v.lost, v.under);
    }
    return NULL;
}

/* 10^(db/2000) without libm: 1/100 dB steps, Q15 */
static int32_t db_gain(int db100)
{
    double g = 1.0;
    if (db100 >= 0)
        return 32768;
    if (db100 < -6000)
        return 0;
    for (int i = 0; i < -db100; i++)
        g *= 0.99884937;                /* 10^(-1/2000) */
    return (int32_t)(g * 32768.0);
}

static void ramp(int32_t to, int ms)
{
    pthread_mutex_lock(&mu);
    int frames = (ms < 10 ? 10 : ms > 5000 ? 5000 : ms) * (RATE / 1000);
    int32_t d = to > duck_gain ? to - duck_gain : duck_gain - to;
    duck_to = to;
    duck_step = d / frames + 1;
    duck_ms = mono_ms();
    pthread_mutex_unlock(&mu);
}

/* Two notes of 90 ms, E and A: up = directions on, down = off. They go the way of a direction, even a muted one. */
static void chime(int up)
{
    static const float W[2] = { 6.2831853f * 659.26f / RATE, 6.2831853f * 880.0f / RATE };
    enum { NOTE = RATE * 9 / 100 };
    uint8_t be[4 * 480];
    pthread_mutex_lock(&mu);
    for (int k = 0; k < 2; k++) {
        /* a sine by its recurrence: no libm here */
        float w = W[up ? k : 1 - k], c = 1.0f - w * w / 2 + w * w * w * w / 24, y0 = 0, y1 = w - w * w * w / 6;
        for (int i = 0; i < NOTE; i += 480) {
            for (int j = 0; j < 480; j++) {
                int at = i + j, left = NOTE - at;
                float env = at < 240 ? at / 240.0f : left < 2400 ? left / 2400.0f : 1.0f, y = 2 * c * y1 - y0;
                int v = (int)(5000.0f * env * y0);
                y0 = y1;
                y1 = y;
                be[4 * j] = be[4 * j + 2] = (uint8_t)((unsigned)v >> 8);
                be[4 * j + 1] = be[4 * j + 3] = (uint8_t)v;
            }
            lane_put(&L[VOICE], be, 480);
        }
    }
    if (L[VOICE].fd < 0)
        L[VOICE].primed = 0;
    L[VOICE].heard_ms = mono_ms();
    int told = L[VOICE].told;
    L[VOICE].told = 1;
    pthread_mutex_unlock(&mu);
    if (!told)
        say("audible voice");
}

static void set_vmute(int on)
{
    pthread_mutex_lock(&mu);
    vmute = on;
    if (on) {
        L[VOICE].rd = L[VOICE].fill = 0;        /* in the middle of a word is fine: that is what was asked for */
        if (duck_to < 32768) {
            duck_to = 32768;
            duck_step = 32768 / (RATE / 4) + 1;
        }
    }
    pthread_mutex_unlock(&mu);
}

static void set_play(int on)
{
    pthread_mutex_lock(&mu);
    want_play = on;
    pthread_cond_broadcast(&cv);
    pthread_mutex_unlock(&mu);
}

static lane_t *lane_of(const char *s)
{
    return !s ? NULL : !strcmp(s, "media") ? &L[MEDIA] : !strcmp(s, "voice") ? &L[VOICE] : NULL;
}

int main(int argc, char **argv)
{
    char line[256];
    pthread_t tm, ts;
    for (int i = 1; i < argc; i++) {
        const char *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(argv[i], "--player") && v)
            player_cmd = v, i++;
        else if (!strcmp(argv[i], "--voice-player") && v)
            voice_cmd = v, i++;
        else if (!strcmp(argv[i], "--target-ms") && v)
            target = atoi(v) * (RATE / 1000), i++;
        else if (!strcmp(argv[i], "--version")) {
            puts("cpaudio 2");
            return 0;
        } else {
            fprintf(stderr, "cpaudio: bad argument %s\n", argv[i]);
            return 2;
        }
    }
    if (!player_cmd) {
        fprintf(stderr, "cpaudio: need --player\n");
        return 2;
    }
    if (target < RATE / 50)
        target = RATE / 50;
    if (target > RATE / 2)
        target = RATE / 2;
    signal(SIGPIPE, SIG_IGN);
    setpriority(PRIO_PROCESS, 0, -10);  /* root only: sound before the picture */
    if (pthread_create(&tm, NULL, mixer, NULL) || pthread_create(&ts, NULL, stats, NULL)) {
        fprintf(stderr, "cpaudio: threads\n");
        return 2;
    }
    while (fgets(line, sizeof line, stdin)) {
        char *sv = NULL, *c = strtok_r(line, " \t\r\n", &sv), *a = strtok_r(NULL, " \t\r\n", &sv),
             *b = strtok_r(NULL, " \t\r\n", &sv);
        if (!c)
            continue;
        lane_t *l = lane_of(a);
        if (!strcmp(c, "open") && l)
            lane_open(l, b);
        else if (!strcmp(c, "close") && l)
            lane_close(l);
        else if (!strcmp(c, "duck") && a)
            ramp(db_gain(atoi(a)), b ? atoi(b) : 500);
        else if (!strcmp(c, "unduck"))
            ramp(32768, a ? atoi(a) : 500);
        else if (!strcmp(c, "play") && a)
            set_play(atoi(a) == 2 && voice_cmd ? 2 : atoi(a) == 1);
        else if (!strcmp(c, "vmute") && a)
            set_vmute(atoi(a) == 1);
        else if (!strcmp(c, "chime") && a)
            chime(atoi(a) == 1);
        else if (!strcmp(c, "quit"))
            break;
        else
            say("error bad command %s", c);
    }
    pthread_mutex_lock(&mu);
    quitting = 1;
    pthread_cond_broadcast(&cv);
    pthread_mutex_unlock(&mu);
    for (int64_t end = mono_ms() + 2500; mono_ms() < end;) {   /* fade 11 ms, player at most 1.7 s; a stuck write()
                                                                is left behind. The clock, not a count of naps: a
                                                                nap can take 16 ms (CarPlay waits 4 s, then kills) */
        pthread_mutex_lock(&mu);
        int done = mixer_done;
        pthread_mutex_unlock(&mu);
        if (done)
            break;
        usleep(10000);
    }
    _exit(0);
}
