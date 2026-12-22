/* cpstream: native CarPlay screen-stream data plane (docs/13 section 20.5, docs/31 section 11).
 *
 * The Python receiver does the one-time control plane (iAP2, pairing, RTSP SETUP). When the phone
 * connects to the screen-stream port, the receiver hands the accepted TCP socket to this process
 * and stops touching it. From then on every byte of video stays in C:
 *
 *   socket -> 128-byte frame header + body -> ChaCha20-Poly1305 (AAD = header, nonce = LE64
 *   frame counter) -> AVCC to Annex-B (in place for 4-byte NAL lengths) -> bounded queue ->
 *   writer thread -> FIFO read by the viewer's gst-launch (MIX hardware decoder)
 *
 * Latency policy: the queue between the socket and the decoder holds at most --max-queue frames.
 * Past that, every queued P-frame is dropped, the last SPS/PPS stays, and the writer waits for the
 * next IDR; a "KF" line on stdout asks the receiver for a key frame (forceKeyFrame). A slow decoder
 * therefore costs one skipped moment of picture, never a picture that lags further and further.
 * The tight cap is armed only once the phone has answered a key-frame probe (see cap_locked);
 * until then, or if it never answers, the cap is 300 units as in the old Python path.
 * The reader never waits on the decoder, so the phone's TCP window stays open.
 *
 *   cpstream --fd N --key HEX64 --fifo PATH [--stats PATH] [--max-queue N] [--kf-probe 0|1] [--aud 0|1]
 *            [--save PATH --save-max BYTES]
 *   cpstream --file CAPTURE --key HEX64 --out PATH      (host test: no queue, no drops)
 *
 * stdout, one line per event, flushed: "VIDEO" (first frame queued), "KF <why>", "BAD <n>",
 * "PROBE answered|ignored ...", "IDR at frame <n>", "EOF <frames>". --stats: key=value lines rewritten (tmp + rename) once a second and at exit.
 * write_busy in the stats = seconds the writer has been stuck in one write() to the FIFO (0 = not
 * writing): a decoder that stopped reading shows up here, and the viewer restarts it (docs/33 section 6).
 *
 * SIGUSR1 = "the viewer is about to start a new decoder on the same FIFO" (it keeps the FIFO open, so the
 * reopen check never sees it; docs/47 section 8). The queue is dropped and the writer waits for the next
 * IDR, which goes out behind the last SPS/PPS: whatever the viewer drains from the FIFO after the
 * signal, the new decoder's first bytes are SPS, PPS, IDR. The car (2026-12-12) without this: the new
 * decoder got P-frames first, MIX failed to init, its replacement never saw a key frame.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif
#include <time.h>
#include <unistd.h>

int cp_aead_decrypt(const uint8_t key[32], const uint8_t nonce[12], const uint8_t *aad, uint32_t aad_len,
                    const uint8_t *ct_tag, uint32_t ct_len, uint8_t *out);

#define HDR 128
#define MAX_BODY (8u << 20)

/* ------------------------------------------------------------------ helpers */
/* The same clock as cp_clock.py: monotonic, from the same base (the unit sets its wall clock from MICOM
 * while we run, 16 years in one step on 2026-12-09); the receiver compares last_frame with its own. */
#define CLOCK_BASE 1000000000.0
static void mono(struct timespec *ts)
{
#ifdef __linux__
    syscall(SYS_clock_gettime, CLOCK_MONOTONIC, ts);        /* glibc 2.15 has the function in librt */
#else
    clock_gettime(CLOCK_MONOTONIC, ts);
#endif
}

static double now_s(void)
{
    struct timespec ts;
    mono(&ts);
    return CLOCK_BASE + ts.tv_sec + ts.tv_nsec / 1e9;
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

static int read_full(int fd, uint8_t *p, size_t n)
{
    size_t got = 0;
    while (got < n) {
        ssize_t r = read(fd, p + got, n - got);
        if (r == 0)
            return 0;
        if (r < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        got += (size_t)r;
    }
    return 1;
}

static int write_full(int fd, const uint8_t *p, size_t n)
{
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        p += w;
        n -= (size_t)w;
    }
    return 0;
}

static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static pthread_mutex_t say_mu = PTHREAD_MUTEX_INITIALIZER;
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

/* ------------------------------------------------------------------ H.264 */
/* avcC record -> Annex-B SPS/PPS; returns length written to out, sets *nal_len. */
size_t cps_config(const uint8_t *c, size_t n, uint8_t *out, size_t cap, int *nal_len)
{
    size_t o = 0, i = 5;
    if (n < 7 || c[0] != 1)
        return 0;
    *nal_len = (c[4] & 3) + 1;
    for (int kind = 0; kind < 2 && i < n; kind++) {
        int count = c[i] & (kind == 0 ? 0x1f : 0xff);
        i++;
        while (count-- > 0 && i + 2 <= n) {
            size_t ln = ((size_t)c[i] << 8) | c[i + 1];
            if (i + 2 + ln > n || o + 4 + ln > cap)
                return o;
            memcpy(out + o, "\0\0\0\1", 4);
            memcpy(out + o + 4, c + i + 2, ln);
            o += 4 + ln;
            i += 2 + ln;
        }
    }
    return o;
}

/* AVCC frame -> Annex-B. With nal_len 4 it works in place (out == f); any other nal_len needs a
 * separate out of at least 4 * n bytes (out != f). Returns bytes written. */
size_t cps_annexb(uint8_t *f, size_t n, int nal_len, uint8_t *out)
{
    size_t i = 0, o = 0;
    while (i + (size_t)nal_len <= n) {
        size_t ln = 0;
        for (int k = 0; k < nal_len; k++)
            ln = (ln << 8) | f[i + k];
        size_t avail = n - i - nal_len;
        if (ln > avail)
            ln = avail;                                  /* truncated unit: keep what is there */
        if (out == f && nal_len == 4) {
            memcpy(f + i, "\0\0\0\1", 4);
        } else {
            memcpy(out + o + 4, f + i + nal_len, ln);
            memcpy(out + o, "\0\0\0\1", 4);
        }
        o += 4 + ln;
        i += nal_len + ln;
    }
    return (out == f && nal_len == 4) ? i : o;
}

int cps_is_idr(const uint8_t *a, size_t n)
{
    for (size_t i = 0; i + 4 < n; i++)
        if (a[i] == 0 && a[i + 1] == 0 && a[i + 2] == 1 && (a[i + 3] & 0x1f) == 5)
            return 1;
    return 0;
}

/* ------------------------------------------------------------------ queue */
typedef struct unit {
    struct unit *next;
    size_t len;
    int kind;                    /* 0 config, 1 idr, 2 p */
    uint8_t data[];
} unit_t;

static struct {
    pthread_mutex_t mu;
    pthread_cond_t cv;
    unit_t *head, *tail;
    int n;
    unit_t *config;              /* copy of the last SPS/PPS */
    int wait_idr;
    int quit;
} Q = {PTHREAD_MUTEX_INITIALIZER, PTHREAD_COND_INITIALIZER, NULL, NULL, 0, NULL, 0, 0};

static struct {
    uint64_t bytes_in, frames_in, op1, op5, other, bad, units_written, dropped, resyncs, kf_asks;
    int max_queue, opens;
    double write_ms_max, decrypt_ms_max, decrypt_ms_sum, t0, first_video, last_frame, last_write, last_kf;
    double write_t0;          /* != 0 while the writer is inside write(): a stalled decoder shows here */
} S;

static int max_queue = 4;
/* --aud 1: an access unit delimiter after every picture (docs/47 section 7). The head unit's h264parse
 * (gst-plugins-bad 0.10.23) ends an access unit only when it sees the next one start, so the last
 * picture before the phone goes quiet (a still screen) stays in the parser: after reverse the fresh
 * key frame waited for the owner's touch. Measured with the car's own gst-launch in the emulator:
 * 21 pictures in, 20 out without, 21 out with the delimiter. */
static int aud = 0;
static const uint8_t AUD_NAL[6] = {0, 0, 0, 1, 0x09, 0xf0};
static const char *fifo_path, *stats_path;
static volatile sig_atomic_t viewer_kick = 0;
static void on_usr1(int sig)
{
    (void)sig;
    viewer_kick = 1;
}

static unit_t *unit_new(const uint8_t *p, size_t n, int kind)
{
    unit_t *u = malloc(sizeof(unit_t) + n);
    if (!u)
        return NULL;
    u->next = NULL;
    u->len = n;
    u->kind = kind;
    memcpy(u->data, p, n);
    return u;
}

static void q_push_locked(unit_t *u)
{
    if (Q.tail)
        Q.tail->next = u;
    else
        Q.head = u;
    Q.tail = u;
    Q.n++;
    if (Q.n > S.max_queue)
        S.max_queue = Q.n;
}

static void resync_locked(const char *why)
{
    while (Q.head) {
        unit_t *u = Q.head;
        Q.head = u->next;
        if (u->kind != 0)
            S.dropped++;
        free(u);
    }
    Q.tail = NULL;
    Q.n = 0;
    Q.wait_idr = 1;                 /* SPS/PPS go out in front of the next IDR (q_put) */
    S.resyncs++;
    S.kf_asks++;
    S.last_kf = now_s();
    say("KF %s", why);
}

static void kick_locked(void)
{
    if (viewer_kick) {
        viewer_kick = 0;
        resync_locked("viewer restarts the decoder");
    }
}

/* Key-frame probe. Dropping to the next IDR is only safe if the phone sends one when asked
 * (forceKeyFrame), which no car run has shown yet. So the tight cap is armed only after a probe:
 * PROBE_AFTER frames into the stream one key frame is requested while nothing is dropped; an IDR
 * within PROBE_WAIT s arms the cap. Otherwise the cap stays at SAFE_QUEUE (the old Python path's
 * 300 units): a slower picture, never a frozen one. --kf-probe 0 arms the cap at once (tests). */
#define PROBE_AFTER 45
#define PROBE_WAIT 2.5
#define SAFE_QUEUE 300
enum { PROBE_OFF, PROBE_PENDING, PROBE_WAITING, PROBE_ANSWERED, PROBE_IGNORED };
static int probe = PROBE_PENDING;
static double probe_t, probe_ms = -1;

static int cap_locked(void)
{
    double t = now_s();
    if (probe == PROBE_PENDING && S.frames_in >= PROBE_AFTER) {
        probe = PROBE_WAITING;
        probe_t = t;
        S.kf_asks++;
        S.last_kf = t;
        say("KF probe");
    } else if (probe == PROBE_WAITING && t - probe_t > PROBE_WAIT) {
        probe = PROBE_IGNORED;
        say("PROBE ignored: the phone sent no key frame in %.1f s; queue cap stays %d", PROBE_WAIT, SAFE_QUEUE);
    }
    return (probe == PROBE_OFF || probe == PROBE_ANSWERED) ? max_queue : SAFE_QUEUE;
}

static void q_put(const uint8_t *p, size_t n, int kind)
{
    pthread_mutex_lock(&Q.mu);
    kick_locked();
    if (kind == 1 && probe == PROBE_WAITING) {
        probe = PROBE_ANSWERED;
        probe_ms = (now_s() - probe_t) * 1000.0;
        say("PROBE answered in %.0f ms: queue cap %d", probe_ms, max_queue);
    }
    int cap = cap_locked();
    if (kind == 0) {
        free(Q.config);
        Q.config = unit_new(p, n, 0);
    }
    if (Q.wait_idr && kind == 2) {
        S.dropped++;
        if (now_s() - S.last_kf > 1.0) {                /* no IDR yet: ask again */
            S.last_kf = now_s();
            S.kf_asks++;
            say("KF again");
        }
        pthread_mutex_unlock(&Q.mu);
        return;
    }
    if (kind == 1 && Q.wait_idr) {
        Q.wait_idr = 0;
        if (Q.config) {                                 /* a fresh decoder starts from SPS/PPS + IDR */
            unit_t *c = unit_new(Q.config->data, Q.config->len, 0);
            if (c)
                q_push_locked(c);
        }
    }
    unit_t *u = unit_new(p, n, kind);
    if (u) {
        q_push_locked(u);
        if (kind != 0 && Q.n > cap + 1)                /* +1: the config that may lead the queue */
            resync_locked("queue");
    }
    pthread_cond_signal(&Q.cv);
    pthread_mutex_unlock(&Q.mu);
}

static int open_fifo(void)
{
    for (;;) {
        pthread_mutex_lock(&Q.mu);
        int quit = Q.quit;
        pthread_mutex_unlock(&Q.mu);
        if (quit)
            return -1;
        int fd = open(fifo_path, O_WRONLY | O_NONBLOCK);
        if (fd >= 0) {
            fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) & ~O_NONBLOCK);
            S.opens++;
            return fd;
        }
        if (errno != ENXIO && errno != ENOENT)
            return -1;
        usleep(200000);                                 /* no reader (decoder) yet */
    }
}

static void *writer(void *arg)
{
    (void)arg;
    int fd = -1;
    for (;;) {
        pthread_mutex_lock(&Q.mu);
        for (;;) {                                      /* a kick may empty the queue: check it last */
            kick_locked();
            if (Q.head || Q.quit)
                break;
            struct timespec ts;
#ifdef __linux__
            mono(&ts);                                  /* Q.cv waits on this clock (main) */
#else
            clock_gettime(CLOCK_REALTIME, &ts);
#endif
            ts.tv_sec++;
            pthread_cond_timedwait(&Q.cv, &Q.mu, &ts);
        }
        if (Q.quit) {
            pthread_mutex_unlock(&Q.mu);
            break;
        }
        unit_t *u = Q.head;
        Q.head = u->next;
        if (!Q.head)
            Q.tail = NULL;
        Q.n--;
        pthread_mutex_unlock(&Q.mu);

        if (fd < 0) {
            fd = open_fifo();
            if (fd < 0) {
                free(u);
                break;
            }
            if (S.opens > 1) {                          /* a new decoder: start from SPS/PPS + IDR */
                pthread_mutex_lock(&Q.mu);
                resync_locked("decoder reopened the FIFO");
                pthread_mutex_unlock(&Q.mu);
                free(u);
                continue;
            }
        }
        double t = now_s();
        pthread_mutex_lock(&Q.mu);
        S.write_t0 = t;
        pthread_mutex_unlock(&Q.mu);
        int wr = write_full(fd, u->data, u->len);
        pthread_mutex_lock(&Q.mu);
        S.write_t0 = 0;
        pthread_mutex_unlock(&Q.mu);
        if (wr < 0) {
            close(fd);
            fd = -1;
            pthread_mutex_lock(&Q.mu);
            resync_locked("decoder gone");
            pthread_mutex_unlock(&Q.mu);
        } else {
            double ms = (now_s() - t) * 1000.0;
            if (ms > S.write_ms_max)
                S.write_ms_max = ms;
            S.units_written++;
            S.last_write = now_s();
        }
        free(u);
    }
    if (fd >= 0)
        close(fd);
    return NULL;
}

/* ------------------------------------------------------------------ stats */
static void write_stats(const char *state)
{
    if (!stats_path)
        return;
    char tmp[512];
    snprintf(tmp, sizeof tmp, "%s.tmp", stats_path);
    FILE *f = fopen(tmp, "w");
    if (!f)
        return;
    double t = now_s();
    pthread_mutex_lock(&Q.mu);
    int qn = Q.n;
    double wt0 = S.write_t0;
    pthread_mutex_unlock(&Q.mu);
    fprintf(f, "write_busy=%.2f\nstate=%s\nframes=%llu\nbytes=%llu\nop1=%llu\nop5=%llu\nother=%llu\nbad=%llu\n"
               "written=%llu\ndropped=%llu\nresyncs=%llu\nkf_asks=%llu\nqueue=%d\nmax_queue=%d\n"
               "queue_cap=%d\nopens=%d\nwrite_ms_max=%.1f\ndecrypt_ms_max=%.2f\ndecrypt_ms_avg=%.3f\n"
               "first_video_s=%.2f\nframe_age=%.2f\nlast_frame=%.3f\nkf_probe=%s\nkf_probe_ms=%.0f\naud=%d\n",
            wt0 > 0 ? t - wt0 : 0.0, state, (unsigned long long)S.frames_in, (unsigned long long)S.bytes_in,
            (unsigned long long)S.op1, (unsigned long long)S.op5, (unsigned long long)S.other,
            (unsigned long long)S.bad, (unsigned long long)S.units_written, (unsigned long long)S.dropped,
            (unsigned long long)S.resyncs, (unsigned long long)S.kf_asks, qn, S.max_queue, max_queue, S.opens,
            S.write_ms_max, S.decrypt_ms_max, S.frames_in ? S.decrypt_ms_sum / (double)S.frames_in : 0.0,
            S.first_video ? S.first_video - S.t0 : -1.0, S.last_frame ? t - S.last_frame : -1.0, S.last_frame,
            (const char *[]){"off", "pending", "waiting", "answered", "ignored"}[probe], probe_ms, aud);
    fclose(f);
    rename(tmp, stats_path);
}

static void *stats_loop(void *arg)
{
    pid_t parent = *(pid_t *)arg;
    for (;;) {
        sleep(1);
        if (getppid() != parent)                        /* the receiver was killed: nobody else ends us while */
            _exit(3);                                   /* the read waits on a phone that is gone */
        pthread_mutex_lock(&Q.mu);
        int quit = Q.quit;
        pthread_mutex_unlock(&Q.mu);
        if (quit)
            break;
        write_stats("running");
    }
    return NULL;
}

/* ------------------------------------------------------------------ the frame loop */
typedef void (*sink_fn)(const uint8_t *p, size_t n, int kind, void *ctx);

static int frame_loop(int in, const uint8_t key[32], sink_fn sink, void *ctx, int save_fd, uint64_t save_max)
{
    uint8_t hdr[HDR];
    size_t cap = 1 << 20;
    uint8_t *body = malloc(cap), *pt = malloc(cap), *cfg = malloc(65536), *ab = NULL;
    size_t ab_cap = 0;
    uint64_t ctr = 0, saved = 0;
    int nal_len = 4, rc;
    if (!body || !pt || !cfg)
        return 2;
    while ((rc = read_full(in, hdr, HDR)) == 1) {
        uint32_t size = hdr[0] | hdr[1] << 8 | hdr[2] << 16 | (uint32_t)hdr[3] << 24;
        int op = hdr[4];
        if (size > MAX_BODY) {
            say("BAD size %u", size);
            rc = -2;
            break;
        }
        if (size > cap) {
            cap = size;
            body = realloc(body, cap);
            pt = realloc(pt, cap);
            if (!body || !pt)
                return 2;
        }
        if ((rc = read_full(in, body, size)) != 1)
            break;
        S.bytes_in += HDR + size;
        if (save_fd >= 0 && saved < save_max) {
            write_full(save_fd, hdr, HDR);
            write_full(save_fd, body, size);
            saved += HDR + size;
        }
        if (op == 1) {
            S.op1++;
            size_t n = cps_config(body, size, cfg, 65536, &nal_len);
            if (n)
                sink(cfg, n, 0, ctx);
            continue;
        }
        if (op == 5) {
            S.op5++;
            continue;
        }
        if (op != 0 || size < 16) {
            S.other++;
            continue;
        }
        uint8_t nonce[12] = {0};
        for (int k = 0; k < 8; k++)
            nonce[4 + k] = (uint8_t)(ctr >> (8 * k));
        ctr++;
        double t = now_s();
        int ok = cp_aead_decrypt(key, nonce, hdr, HDR, body, size - 16, pt) == 0;
        double ms = (now_s() - t) * 1000.0;
        S.decrypt_ms_sum += ms;
        if (ms > S.decrypt_ms_max)
            S.decrypt_ms_max = ms;
        if (!ok) {
            S.bad++;
            if (S.bad == 1 || S.bad == 10 || S.bad == 100)
                say("BAD %llu", (unsigned long long)S.bad);
            continue;
        }
        S.frames_in++;
        S.last_frame = now_s();
        uint8_t *dst = pt;
        if (nal_len != 4) {                             /* the iPhone uses 4; others grow the data */
            if (ab_cap < 4u * size) {
                ab_cap = 4u * size;
                ab = realloc(ab, ab_cap);
                if (!ab)
                    return 2;
            }
            dst = ab;
        }
        size_t n = cps_annexb(pt, size - 16, nal_len, dst);
        int kind = cps_is_idr(dst, n) ? 1 : 2;
        if (kind == 1)                                  /* rare (start, forceKeyFrame): the log times the answer */
            say("IDR at frame %llu", (unsigned long long)S.frames_in);
        if (aud && n + sizeof AUD_NAL <= (dst == pt ? (size_t)size : ab_cap)) {
            memcpy(dst + n, AUD_NAL, sizeof AUD_NAL);   /* pt holds size bytes, n <= size - 16 */
            n += sizeof AUD_NAL;
        }
        sink(dst, n, kind, ctx);
        if (!S.first_video) {
            S.first_video = now_s();
            say("VIDEO");
        }
    }
    free(body);
    free(pt);
    free(cfg);
    free(ab);
    return rc < 0 ? 1 : 0;
}

static void sink_queue(const uint8_t *p, size_t n, int kind, void *ctx)
{
    (void)ctx;
    q_put(p, n, kind);
}

static void sink_file(const uint8_t *p, size_t n, int kind, void *ctx)
{
    (void)kind;
    write_full(*(int *)ctx, p, n);
}

static int in_fd = -1;
static void on_term(int sig)
{
    (void)sig;
    if (in_fd >= 0)
        shutdown(in_fd, SHUT_RD);                       /* wakes the blocked read: the loop ends */
}

int main(int argc, char **argv)
{
    int in = -1, save_fd = -1;
    uint64_t save_max = 0;
    const char *keyhex = NULL, *file = NULL, *out = NULL, *save = NULL;
    uint8_t key[32];
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(a, "--fd") && v) in = atoi(v), i++;
        else if (!strcmp(a, "--key") && v) keyhex = v, i++;
        else if (!strcmp(a, "--fifo") && v) fifo_path = v, i++;
        else if (!strcmp(a, "--stats") && v) stats_path = v, i++;
        else if (!strcmp(a, "--max-queue") && v) max_queue = atoi(v), i++;
        else if (!strcmp(a, "--aud") && v) aud = atoi(v) ? 1 : 0, i++;
        else if (!strcmp(a, "--kf-probe") && v) probe = atoi(v) ? PROBE_PENDING : PROBE_OFF, i++;
        else if (!strcmp(a, "--file") && v) file = v, i++;
        else if (!strcmp(a, "--out") && v) out = v, i++;
        else if (!strcmp(a, "--save") && v) save = v, i++;
        else if (!strcmp(a, "--save-max") && v) save_max = strtoull(v, NULL, 10), i++;
        else if (!strcmp(a, "--version")) { puts("cpstream 1"); return 0; }
        else { fprintf(stderr, "cpstream: bad argument %s\n", a); return 2; }
    }
    if (hexkey(keyhex, key) < 0) {
        fprintf(stderr, "cpstream: --key needs 64 hex digits\n");
        return 2;
    }
    if (max_queue < 1)
        max_queue = 1;
    signal(SIGPIPE, SIG_IGN);
    S.t0 = now_s();

    if (file) {                                         /* host test: capture file -> Annex-B file */
        int f = open(file, O_RDONLY), o = out ? open(out, O_WRONLY | O_CREAT | O_TRUNC, 0644) : -1;
        if (f < 0 || o < 0) {
            perror("cpstream");
            return 2;
        }
        int rc = frame_loop(f, key, sink_file, &o, -1, 0);
        close(o);
        say("EOF %llu bad %llu", (unsigned long long)S.frames_in, (unsigned long long)S.bad);
        return rc;
    }
    if (in < 0 || !fifo_path) {
        fprintf(stderr, "cpstream: need --fd and --fifo (or --file and --out)\n");
        return 2;
    }
    if (save && save_max)
        save_fd = open(save, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    in_fd = in;
    fcntl(in, F_SETFL, fcntl(in, F_GETFL) & ~O_NONBLOCK);   /* a Python socket with a timeout is O_NONBLOCK */
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sa.sa_flags = SA_RESTART;
    sigaction(SIGUSR1, &sa, NULL);
#ifdef __linux__
    pthread_condattr_t ca;
    pthread_condattr_init(&ca);
    pthread_condattr_setclock(&ca, CLOCK_MONOTONIC);
    pthread_cond_init(&Q.cv, &ca);
#endif
    static pid_t parent;
    parent = getppid();
    pthread_t tw, ts;
    pthread_create(&tw, NULL, writer, NULL);
    pthread_create(&ts, NULL, stats_loop, &parent);
    int rc = frame_loop(in, key, sink_queue, NULL, save_fd, save_max);
    for (int i = 0; i < 50; i++) {                      /* let the decoder take what is queued: <= 0.5 s */
        pthread_mutex_lock(&Q.mu);
        int left = Q.n;
        pthread_mutex_unlock(&Q.mu);
        if (!left)
            break;
        usleep(10000);
    }
    usleep(20000);                                      /* the unit being written when the queue emptied */
    pthread_mutex_lock(&Q.mu);
    Q.quit = 1;
    pthread_cond_broadcast(&Q.cv);
    pthread_mutex_unlock(&Q.mu);
    (void)tw;
    (void)ts;                    /* not joined: the writer may sit in write() on a stuck decoder */
    write_stats("ended");
    if (save_fd >= 0)
        close(save_fd);
    say("EOF %llu", (unsigned long long)S.frames_in);
    _exit(rc);
}
