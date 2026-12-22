/* The stderr of aplay and arecord, for cpaudio and cpsiri. The unit's ALSA library writes five debug lines for every
 * wait ("snd1_pcm_wait_nocheck", 24 KB a second, emulator 2026-12-22): kept in a file they would fill the 20 MB /tmp
 * in a quarter of an hour of music. Their real words are passed on to our own stderr, CPERR_MAX lines at most. */
#ifndef CPERR_H
#define CPERR_H
#define CPERR_MAX 40

static void *cperr_reader(void *arg)
{
    static pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
    static int told;
    int fd = *(int *)arg;
    char b[512], line[200];
    size_t n = 0;
    ssize_t k;
    free(arg);
    while ((k = read(fd, b, sizeof b)) > 0 || (k < 0 && errno == EINTR))
        for (ssize_t i = 0; i < k; i++) {
            if (b[i] != '\n') {
                if (n < sizeof line - 1)
                    line[n++] = b[i];
                continue;
            }
            line[n] = 0;
            n = 0;
            if (strstr(line, "pcm_wait_nocheck"))
                continue;
            pthread_mutex_lock(&m);
            if (told < CPERR_MAX) {
                told++;
                fprintf(stderr, "%s\n", line);
            }
            pthread_mutex_unlock(&m);
        }
    close(fd);
    return NULL;
}

/* A descriptor for the child's stderr (the caller closes its copy after the fork), or -1: use /dev/null. */
static int cperr_open(void)
{
    int p[2], *a = malloc(sizeof *a);
    pthread_t t;
    if (!a || pipe(p) < 0) {
        free(a);
        return -1;
    }
    fcntl(p[0], F_SETFD, FD_CLOEXEC);
    fcntl(p[1], F_SETFD, FD_CLOEXEC);
    *a = p[0];
    if (pthread_create(&t, NULL, cperr_reader, a) != 0) {
        free(a);
        close(p[0]);
        close(p[1]);
        return -1;
    }
    pthread_detach(t);
    return p[1];
}
#endif
