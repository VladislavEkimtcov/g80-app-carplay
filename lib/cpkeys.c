/* cpkeys: the steering wheel's buttons for CarPlay (spec 80 section 12). Voice: held = CarPlay's Siri, pressed = the
 * car's own voice command. MUTE: held, or pressed while a direction is spoken = directions off or on. SEEK while
 * CarPlay is the car's source: the phone's next / previous. CALL and END while the phone's own call rings or runs.
 *
 * UISM starts the factory voice recognition on the button's DOWN edge, so a hold can only be told from a press by
 * holding the press back. This process grabs the car's button device (EVIOCGRAB) and puts a uinput stand-in in front
 * of Xorg. Every other key goes through at once, unchanged.
 *
 *   cpkeys [--buttons DEV] [--uinput DEV] [--voice 59] [--long 76] [--hold-ms 500] [--pre-ms 250]
 *   cpkeys --sim        the decisions alone (host tests): "T key CODE VAL" | "T tick" | "T COMMAND N" (as on stdin)
 *   cpkeys --version
 *
 * stdin, one command per line (its end = give the buttons back and quit):
 *   siri 1|0     Siri is open: every voice press is Siri's, from its down edge
 *   pass 1|0     the car is using its microphone (call, own voice command): every key goes to the car
 *   voice 1|0    0 = the voice button is the car's alone (from the start: 1)
 *   mute 0|1|2   1 = MUTE held is ours; 2 = a direction is spoken now: a press is ours too (from the start: 0)
 *   media 1|0    SEEK is ours (from the start: 0)
 *   call 1|0     CALL and END are ours (from the start: 0)
 *   hb           the receiver lives (once a second; none for 6 s: every key goes to the car until the next one)
 *   quit
 * stdout: ready | pre | hold | up | tap | mute | next 1|0 | prev 1|0 | call 1|0 | end 1|0 | error TEXT
 *   pre = held for 250 ms, hold = this press is Siri's (now down), up = its release, tap = a short press, sent on
 *   A release always goes the way its press went.
 *
 * Codes (docs/56): 59, 76, 16 and 17 were seen on the car; 61 to 65 follow from the factory's table, whose 59 was
 * right. A wrong one costs nothing: that key keeps doing what the car does with it.
 *
 * It must never cost the driver a button: the grab is taken only when Xorg reads the stand-in and no key is held; it
 * is given back only when no key is held (3 s at most); alarm() ends the process if its loop hangs, and the kernel
 * then frees the grab and removes the stand-in.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

/* ------------------------------------------------------------------ the decisions (no I/O, time given) */
enum { V_IDLE, V_WAIT, V_SIRI, V_PASS };
#define TAP_GAP_MS 60                   /* a sent-on press is this long (the car's own: 102 ms) */

#define K_CALL 61
#define K_END 62
#define K_MUTE 63

/* the keys that are ours or the car's as a whole: from their press to their release */
enum { G_MEDIA, G_CALL };
static const struct { int code, group; const char *down, *up; } PLAIN[] = {
    { 16, G_MEDIA, "next 1", "next 0" }, { 64, G_MEDIA, "next 1", "next 0" },
    { 17, G_MEDIA, "prev 1", "prev 0" }, { 65, G_MEDIA, "prev 1", "prev 0" },
    { K_CALL, G_CALL, "call 1", "call 0" }, { K_END, G_CALL, "end 1", "end 0" },
};
#define N_PLAIN ((int)(sizeof PLAIN / sizeof PLAIN[0]))

typedef struct {
    int voice, longk, hold_ms, pre_ms;
    int siri, pass, voice_on, mute_on, media, call;
    int v, pre_said, long_down;
    int64_t t0, up_at;                  /* up_at: when a sent-on press is released, 0 = none */
    int m;                              /* MUTE: V_IDLE, V_WAIT, V_SIRI = ours, V_PASS */
    int64_t mt0, mup_at;
    int taken[N_PLAIN];
} logic_t;

static void (*emit)(int code, int val);
static void (*say)(const char *s);

static void tap_end(logic_t *g)
{
    if (g->up_at) {
        g->up_at = 0;
        emit(g->voice, 0);
    }
}

static void mute_end(logic_t *g)
{
    if (g->mup_at) {
        g->mup_at = 0;
        emit(K_MUTE, 0);
    }
}

static void mute_tick(logic_t *g, int64_t now)
{
    if (g->mup_at && now >= g->mup_at)
        mute_end(g);
    if (g->m != V_WAIT)
        return;
    if (g->pass) {
        g->m = V_PASS;
        emit(K_MUTE, 1);
    } else if (now - g->mt0 >= g->hold_ms) {
        g->m = V_SIRI;
        say("mute");
    }
}

static void on_mute(logic_t *g, int val, int64_t now)
{
    if (val == 1) {
        mute_end(g);
        if (g->pass || !g->mute_on) {
            g->m = V_PASS;
            emit(K_MUTE, 1);
        } else if (g->mute_on == 2) {
            g->m = V_SIRI;
            say("mute");
        } else {
            g->m = V_WAIT;
            g->mt0 = now;
        }
    } else if (val == 0) {
        int was = g->m;
        g->m = V_IDLE;
        if (was == V_WAIT) {            /* the car's own mute, as long as the press was */
            emit(K_MUTE, 1);
            g->mup_at = now + TAP_GAP_MS;
        } else if (was == V_PASS)
            emit(K_MUTE, 0);
    } else if (g->m == V_PASS)
        emit(K_MUTE, val);
}

static int on_plain(logic_t *g, int code, int val)      /* 1 = it is not the car's */
{
    for (int i = 0; i < N_PLAIN; i++) {
        if (PLAIN[i].code != code)
            continue;
        if (val == 1)
            g->taken[i] = !g->pass && (PLAIN[i].group == G_MEDIA ? g->media : g->call);
        if (!g->taken[i])
            return 0;
        if (val != 2)
            say(val ? PLAIN[i].down : PLAIN[i].up);
        if (val == 0)
            g->taken[i] = 0;
        return 1;
    }
    return 0;
}

static void on_tick(logic_t *g, int64_t now)
{
    mute_tick(g, now);
    if (g->up_at && now >= g->up_at)
        tap_end(g);
    if (g->v != V_WAIT)
        return;
    if (g->pass || !g->voice_on) {      /* a call came in: the press is the car's after all */
        g->v = V_PASS;
        emit(g->voice, 1);
        return;
    }
    if (!g->pre_said && now - g->t0 >= g->pre_ms) {
        g->pre_said = 1;
        say("pre");
    }
    if (now - g->t0 >= g->hold_ms) {
        g->v = V_SIRI;
        say("hold");
    }
}

static void on_key(logic_t *g, int code, int val, int64_t now)
{
    on_tick(g, now);
    if (code == g->longk) {             /* the MICOM's "held" pulse: it opens Bluetooth Siri in the car */
        int ours = g->v == V_SIRI || g->v == V_WAIT || (g->siri && !g->pass && g->voice_on);
        if (val ? ours : !g->long_down)
            return;                     /* and a release goes the way its press went */
        g->long_down = val != 0;
        emit(code, val);
        return;
    }
    if (code == K_MUTE) {
        on_mute(g, val, now);
        return;
    }
    if (code != g->voice) {
        if (!on_plain(g, code, val))
            emit(code, val);
        return;
    }
    if (val == 1) {
        tap_end(g);
        if (g->pass || !g->voice_on) {
            g->v = V_PASS;
            emit(code, 1);
        } else if (g->siri) {
            g->v = V_SIRI;
            say("hold");
        } else {
            g->v = V_WAIT;
            g->t0 = now;
            g->pre_said = 0;
        }
    } else if (val == 0) {
        int was = g->v;
        g->v = V_IDLE;
        if (was == V_WAIT) {
            say("tap");
            emit(code, 1);
            g->up_at = now + TAP_GAP_MS;
        } else if (was == V_SIRI) {
            say("up");
        } else if (was == V_PASS) {
            emit(code, 0);
        }                               /* V_IDLE: the press was before the grab */
    } else if (g->v == V_PASS) {
        emit(code, val);
    }
}

/* "NAME N": what the receiver says about the keys. 1 = done, 0 = not one of these. */
static int setting(logic_t *g, const char *name, int n)
{
    int *to = !strcmp(name, "siri") ? &g->siri : !strcmp(name, "pass") ? &g->pass : !strcmp(name, "voice") ? &g->voice_on :
              !strcmp(name, "mute") ? &g->mute_on : !strcmp(name, "media") ? &g->media : !strcmp(name, "call") ? &g->call :
              NULL;
    if (!to || n < 0 || n > (to == &g->mute_on ? 2 : 1))
        return 0;
    *to = n;
    return 1;
}

static void say_out(const char *s)
{
    char b[160];
    int n = snprintf(b, sizeof b, "%s\n", s);
    ssize_t r = write(1, b, (size_t)n);     /* non-blocking in the real run: a reader that hangs costs a word only */
    (void)r;
}

static int number(const char *s, int lo, int hi, int *out)
{
    char *e;
    long v = strtol(s, &e, 10);
    if (e == s || *e || v < lo || v > hi)
        return -1;
    *out = (int)v;
    return 0;
}

/* ------------------------------------------------------------------ host tests */
static void sim_emit(int code, int val)
{
    printf("key %d %d\n", code, val);
    fflush(stdout);
}

static int sim(logic_t *g)
{
    char line[128], c[16];
    long long t;
    int a, b;
    emit = sim_emit;
    while (fgets(line, sizeof line, stdin)) {
        int n = sscanf(line, "%lld %15s %d %d", &t, c, &a, &b);
        if (n < 2)
            continue;
        /* the real loop wakes at every deadline */
        for (int i = 0; i < 4; i++)
            on_tick(g, t);
        if (!strcmp(c, "key") && n == 4)
            on_key(g, a, b, t);
        else if (n == 3 && setting(g, c, a))
            on_tick(g, t);
        fflush(stdout);
    }
    return 0;
}

#ifdef __linux__
/* ------------------------------------------------------------------ the devices */
#include <dirent.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <linux/input.h>
#include <linux/uinput.h>

#define NAME "G80 CarPlay Buttons"
#define BITS (KEY_MAX / 8 + 1)
#define HB_MS 6000

static int ufd = -1, bfd = -1;
static uint8_t held[BITS];              /* what the stand-in has down */

static int64_t mono_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static int64_t next_ms(const logic_t *g, int64_t now)       /* until on_tick has something to do; -1 = nothing */
{
    int64_t w = -1;
    if (g->v == V_WAIT)
        w = g->t0 + (g->pre_said ? g->hold_ms : g->pre_ms) - now;
    if (g->up_at && (w < 0 || g->up_at - now < w))
        w = g->up_at - now;
    if (g->mup_at && (w < 0 || g->mup_at - now < w))
        w = g->mup_at - now;
    if (g->m == V_WAIT && (w < 0 || g->mt0 + g->hold_ms - now < w))
        w = g->mt0 + g->hold_ms - now;
    return (g->v == V_WAIT || g->up_at || g->m == V_WAIT || g->mup_at) && w < 0 ? 0 : w;
}

static void put(int type, int code, int val)
{
    struct input_event e;
    memset(&e, 0, sizeof e);
    e.type = (uint16_t)type;
    e.code = (uint16_t)code;
    e.value = val;
    /* one event per write: the 2.6.37 uinput takes only the first of a batch */
    if (write(ufd, &e, sizeof e) != (ssize_t)sizeof e)
        _exit(4);                       /* no way to pass keys on: the kernel gives the buttons back */
}

static void dev_emit(int code, int val)
{
    if (code < 0 || code > KEY_MAX)
        return;
    if (val)
        held[code / 8] |= (uint8_t)(1 << (code % 8));
    else
        held[code / 8] &= (uint8_t)~(1 << (code % 8));
    put(EV_KEY, code, val);
    put(EV_SYN, SYN_REPORT, 0);
}

static int any_down(void)               /* the code of a held key of the car's device, 0 = none, -1 = cannot be asked */
{
    uint8_t k[BITS];
    memset(k, 0, sizeof k);
    if (ioctl(bfd, EVIOCGKEY(sizeof k), k) < 0)
        return -1;
    for (int c = 0; c <= KEY_MAX; c++)
        if (k[c / 8] & (1 << (c % 8)))
            return c;
    return 0;
}

static int stand_in(const char *path)
{
    struct uinput_user_dev d;
    uint8_t bits[BITS];
    memset(bits, 0, sizeof bits);
    if (ioctl(bfd, EVIOCGBIT(EV_KEY, sizeof bits), bits) < 0)
        return -1;
    ufd = open(path, O_WRONLY | O_CLOEXEC);
    if (ufd < 0 || ioctl(ufd, UI_SET_EVBIT, EV_KEY) < 0)
        return -1;
    for (int c = 1; c <= KEY_MAX; c++)
        if (bits[c / 8] & (1 << (c % 8)) && ioctl(ufd, UI_SET_KEYBIT, c) < 0)
            return -1;
    memset(&d, 0, sizeof d);
    strcpy(d.name, NAME);
    d.id.bustype = BUS_VIRTUAL;         /* not 016e:0002: udev would name it /dev/input/micom/buttons */
    d.id.vendor = 0x1209;
    d.id.product = 0x5827;
    d.id.version = 1;
    if (write(ufd, &d, sizeof d) != (ssize_t)sizeof d || ioctl(ufd, UI_DEV_CREATE) < 0)
        return -1;
    return 0;
}

/* /dev/input/eventN of the stand-in, from /proc/bus/input/devices */
static int event_node(char *out, size_t n)
{
    char line[512];
    int mine = 0, got = 0;
    FILE *f = fopen("/proc/bus/input/devices", "re");
    if (!f)
        return 0;
    while (!got && fgets(line, sizeof line, f)) {
        if (line[0] == 'N')
            mine = strstr(line, "\"" NAME "\"") != NULL;
        else if (mine && line[0] == 'H') {
            char *p = strstr(line, "event");
            int k;
            if (p && sscanf(p, "event%d", &k) == 1) {
                snprintf(out, n, "/dev/input/event%d", k);
                got = 1;
            }
        }
    }
    fclose(f);
    return got;
}

static int is_x(const char *pid)
{
    char p[64], c[32] = "";
    snprintf(p, sizeof p, "/proc/%s/stat", pid);
    FILE *f = fopen(p, "re");
    if (!f)
        return 0;
    int k = fscanf(f, "%*d (%31[^)])", c);
    fclose(f);
    return k == 1 && (!strcmp(c, "Xorg") || !strcmp(c, "X"));
}

static int x_has(const char *node)
{
    int got = 0;
    struct dirent *e, *g;
    DIR *d = opendir("/proc");
    while (d && !got && (e = readdir(d))) {
        if (e->d_name[0] < '0' || e->d_name[0] > '9' || !is_x(e->d_name))
            continue;
        char p[300], l[128], q[600];
        snprintf(p, sizeof p, "/proc/%s/fd", e->d_name);
        DIR *fd = opendir(p);
        while (fd && !got && (g = readdir(fd))) {
            snprintf(q, sizeof q, "%s/%s", p, g->d_name);
            ssize_t n = readlink(q, l, sizeof l - 1);
            if (n > 0) {
                l[n] = 0;
                got = !strcmp(l, node);
            }
        }
        if (fd)
            closedir(fd);
    }
    if (d)
        closedir(d);
    return got;
}

static int fail(const char *what)
{
    char b[140];
    snprintf(b, sizeof b, "error %s: %s", what, strerror(errno));
    say_out(b);
    return 3;
}

static volatile sig_atomic_t stop;
static void on_term(int s)
{
    (void)s;
    stop = 1;
}

/* Commands wait in this buffer; returns 0 at the end of stdin. */
static int commands(logic_t *g, int64_t now, int64_t *hb)
{
    static char b[512];
    static size_t have;
    ssize_t n = read(0, b + have, sizeof b - 1 - have);
    if (n == 0 || (n < 0 && errno != EAGAIN && errno != EINTR))
        return 0;
    if (n < 0)
        return 1;
    have += (size_t)n;
    b[have] = 0;
    char *p = b, *e;
    while ((e = strchr(p, '\n'))) {
        *e = 0;
        *hb = now;
        char *sp = strchr(p, ' ');
        if (!strcmp(p, "quit"))
            return 0;
        if (sp && sp[1] >= '0' && sp[1] <= '9' && !sp[2]) {
            *sp = 0;
            if (!setting(g, p, sp[1] - '0'))
                say_out("error bad command");
        } else if (strcmp(p, "hb"))
            say_out("error bad command");
        p = e + 1;
    }
    have = strlen(p);
    if (have >= sizeof b - 1)
        have = 0;
    memmove(b, p, have);
    return 1;
}

static int run(logic_t *g, const char *buttons, const char *uinput)
{
    char node[64] = "";
    int64_t t0 = mono_ms(), hb;
    alarm(10);
    setpriority(PRIO_PROCESS, 0, -15);  /* root only: a button must not wait for the picture */
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);
    signal(SIGHUP, on_term);
    signal(SIGPIPE, SIG_IGN);
    fcntl(1, F_SETFL, fcntl(1, F_GETFL) | O_NONBLOCK);
    fcntl(0, F_SETFL, fcntl(0, F_GETFL) | O_NONBLOCK);
    bfd = open(buttons, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (bfd < 0)
        return fail("no button device");
    if (stand_in(uinput) < 0)
        return fail("no stand-in");
    while (!(node[0] || event_node(node, sizeof node)) || !x_has(node)) {
        if (mono_ms() - t0 > 5000) {
            errno = ETIMEDOUT;
            return fail("Xorg does not read the stand-in");
        }
        usleep(50000);
    }
    usleep(300000);                     /* it opens a device before it has switched it on */
    /* the grab, only between two presses: Xorg must see the release of what it saw go down */
    for (t0 = mono_ms();;) {
        if (!any_down()) {
            if (ioctl(bfd, EVIOCGRAB, 1) < 0)
                return fail("the buttons are in use");
            if (!any_down())
                break;
            ioctl(bfd, EVIOCGRAB, 0);
        }
        if (mono_ms() - t0 > 4000) {
            char b[60];
            snprintf(b, sizeof b, "button %d is held", any_down());
            errno = EBUSY;
            return fail(b);
        }
        usleep(30000);
    }
    struct input_event ev[32];
    while (read(bfd, ev, sizeof ev) > 0)
        ;                               /* what came before the grab has reached Xorg by itself */
    say_out("ready");
    emit = dev_emit;
    hb = mono_ms();
    int open_in = 1;
    int64_t end = 0;
    for (;;) {
        alarm(3);
        int64_t now = mono_ms();
        if ((stop || !open_in) && !end)
            end = now + 3000;
        int alone = end || now - hb > HB_MS, pass = g->pass;
        if (alone)
            g->pass = 1;                /* nobody to answer: the car gets every key */
        on_tick(g, now);
        if (end && ((!any_down() && !g->up_at && !g->mup_at) || now >= end))
            break;
        int64_t w = next_ms(g, now);
        if (w < 0 || w > 500)
            w = 500;
        if (end && w > 20)
            w = 20;
        struct pollfd p[2] = { { bfd, POLLIN, 0 }, { open_in ? 0 : -1, POLLIN, 0 } };
        int k = poll(p, 2, (int)w);
        now = mono_ms();
        if (k > 0 && p[0].revents) {
            ssize_t n = read(bfd, ev, sizeof ev);
            if (n == 0 || (n < 0 && errno != EAGAIN && errno != EINTR))
                break;                  /* the button device is gone */
            for (int i = 0; n > 0 && i < (int)(n / (ssize_t)sizeof ev[0]); i++)
                if (ev[i].type == EV_KEY)
                    on_key(g, ev[i].code, ev[i].value, now);
        }
        g->pass = pass;
        if (k > 0 && p[1].revents && !commands(g, now, &hb))
            open_in = 0;
    }
    ioctl(bfd, EVIOCGRAB, 0);
    for (int c = 0; c <= KEY_MAX; c++)
        if (held[c / 8] & (1 << (c % 8)))
            dev_emit(c, 0);
    usleep(50000);                      /* Xorg reads the last of it */
    ioctl(ufd, UI_DEV_DESTROY);
    return 0;
}
#else
static int run(logic_t *g, const char *buttons, const char *uinput)
{
    (void)g, (void)buttons, (void)uinput;
    say_out("error no input devices on this system");
    return 3;
}
#endif

int main(int argc, char **argv)
{
    logic_t g;
    const char *buttons = "/dev/input/micom/buttons", *uinput = "/dev/uinput";
    int simulate = 0, bad = 0;
    memset(&g, 0, sizeof g);
    g.voice = 59, g.longk = 76, g.hold_ms = 500, g.pre_ms = 250, g.voice_on = 1;
    say = say_out;
    for (int i = 1; i < argc && !bad; i++) {
        const char *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(argv[i], "--version")) {
            puts("cpkeys 2");
            return 0;
        }
        if (!strcmp(argv[i], "--sim")) {
            simulate = 1;
            continue;
        }
        if (!v)
            bad = 1;
        else if (!strcmp(argv[i], "--buttons"))
            buttons = v;
        else if (!strcmp(argv[i], "--uinput"))
            uinput = v;
        else if (!strcmp(argv[i], "--voice"))
            bad = number(v, 1, 255, &g.voice) < 0;
        else if (!strcmp(argv[i], "--long"))
            bad = number(v, 1, 255, &g.longk) < 0;
        else if (!strcmp(argv[i], "--hold-ms"))
            bad = number(v, 200, 900, &g.hold_ms) < 0;
        else if (!strcmp(argv[i], "--pre-ms"))
            bad = number(v, 50, 900, &g.pre_ms) < 0;
        else
            bad = 1;
        i++;
    }
    if (bad) {
        fprintf(stderr, "cpkeys: bad arguments\n");
        return 2;
    }
    return simulate ? sim(&g) : run(&g, buttons, uinput);
}
