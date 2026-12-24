/* cplevel.h: the driver's volume for a voice (cpaudio's directions, cpsiri's Siri and calls): whole dB, and a soft
 * ceiling instead of clipping when it is raised. 0 dB changes nothing, bit for bit. */
#ifndef CPLEVEL_H
#define CPLEVEL_H
#include <stdint.h>

#define LEVEL_MAX 12                    /* dB, either way */

static inline float level_of(int db)    /* no libm in cpaudio */
{
    float g = 1.0f;
    db = db > LEVEL_MAX ? LEVEL_MAX : db < -LEVEL_MAX ? -LEVEL_MAX : db;
    for (; db > 0; db--)
        g *= 1.1220185f;
    for (; db < 0; db++)
        g /= 1.1220185f;
    return g;
}

static inline int16_t level_one(int16_t s, float g)
{
    const float knee = 22000.0f, room = 32767.0f - 22000.0f;
    float y = (float)s * g, a = y < 0 ? -y : y;
    if (g > 1.0f && a > knee) {
        float t = (a - knee) / room;
        a = knee + room * t / (1.0f + t);
    }
    return (int16_t)(y < 0 ? -a : a);
}

static inline void level_run(int16_t *s, int n, float g)
{
    if (g != 1.0f)
        for (int i = 0; i < n; i++)
            s[i] = level_one(s[i], g);
}
#endif
