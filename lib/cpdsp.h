/* cpdsp: the car's loudspeakers taken out of the car's microphone (spec 80 section 12.2). 16 kHz mono, not thread-safe. */
#ifndef CPDSP_H
#define CPDSP_H
#include <stdint.h>

#define CPDSP_FRAME 320                 /* 20 ms */

typedef struct cpdsp cpdsp_t;

typedef struct {
    int locked;                         /* the echo's delay is known */
    int ready;                          /* the canceller has learned the car: both may talk at once */
    int far;                            /* the loudspeakers have something to say in this frame */
    int delay_ms;                       /* written to the player -> back in the microphone, by the counts of samples */
    int erle_db;                        /* how much of the echo is gone, before the last clean-up */
    int leak;                           /* 0..100: how much what is left still looks like the loudspeakers */
} cpdsp_info_t;

cpdsp_t *cpdsp_new(void);               /* NULL = no memory */
/* a new stream in the same car: counts from zero, what was learned about the cabin is kept if it still fits */
void cpdsp_restart(cpdsp_t *d, int denoise_db);
void cpdsp_free(cpdsp_t *d);
/* every sample given to the loudspeakers, in order, silence too */
void cpdsp_far(cpdsp_t *d, const int16_t *s, int n);
/* microphone samples that were thrown away: the count must stay right */
void cpdsp_skip(cpdsp_t *d, int n);
/* one frame of the microphone -> what the other side should hear */
void cpdsp_near(cpdsp_t *d, const int16_t *mic, int16_t *out);
void cpdsp_info(const cpdsp_t *d, cpdsp_info_t *i);
#endif
