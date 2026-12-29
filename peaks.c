/* Finds the loud points in sound, for localmatch.py: which pitch stands out, and when.
 *
 * 16 kHz mono in; out come points (frame, bin): a frame every HOP samples (16 ms), bins 15.6 Hz
 * apart. A point is the loudest in its surroundings (0.2 s either way, 230 Hz up and down) and
 * louder than that pitch has been lately, so a steady hum gives none.
 *
 * install.sh builds it: cc -O2 -shared -fPIC -o peaks.so peaks.c -lm
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define SIZE 1024
#define HOP 256
#define LOW 16                  /* 250 Hz */
#define HIGH 400                /* 6250 Hz */
#define AROUND_T 12
#define AROUND_F 15
#define FRAMES (2 * AROUND_T + 1)
#define OVER 1.0f               /* natural log of the power: 4.3 dB over that pitch's average */
#define FAINT 9.0f              /* power below which nothing counts (about a sample's rounding) */
#define PI 3.14159265358979323846

typedef struct {
    float window[SIZE], cosines[SIZE / 2], sines[SIZE / 2];
    int16_t tail[SIZE];
    int have;                   /* samples in tail since the last frame */
    float level[FRAMES][HIGH + AROUND_F + 1];
    uint8_t stands_out[FRAMES][HIGH + 1];
    float usual[HIGH + AROUND_F + 1];
    uint32_t frame;             /* frames done */
} Finder;

Finder *finder_new(void) {
    Finder *f = calloc(1, sizeof *f);
    if (!f) return NULL;
    for (int i = 0; i < SIZE; i++) f->window[i] = 0.5 - 0.5 * cos(2 * PI * i / SIZE);
    for (int i = 0; i < SIZE / 2; i++) {
        f->cosines[i] = cos(2 * PI * i / SIZE);
        f->sines[i] = -sin(2 * PI * i / SIZE);
    }
    return f;
}

void finder_free(Finder *f) { free(f); }

static void fft(const Finder *f, float *re, float *im) {
    for (int i = 1, j = 0; i < SIZE; i++) {
        int bit = SIZE >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j |= bit;
        if (i < j) { float t = re[i]; re[i] = re[j]; re[j] = t; }     /* im is all zeros still */
    }
    for (int len = 2; len <= SIZE; len <<= 1) {
        int half = len / 2, step = SIZE / len;
        for (int s = 0; s < SIZE; s += len)
            for (int k = 0; k < half; k++) {
                float c = f->cosines[k * step], d = f->sines[k * step];
                float *ar = re + s + k, *ai = im + s + k, *br = ar + half, *bi = ai + half;
                float x = *br * c - *bi * d, y = *br * d + *bi * c;
                *br = *ar - x; *bi = *ai - y; *ar += x; *ai += y;
            }
    }
}

/* Is (row, b) the loudest around? Of two equal ones the first counts. */
static int is_peak(const Finder *f, int row, int b) {
    float v = f->level[row][b];
    for (int k = b - AROUND_F; k <= b + AROUND_F; k++)
        if (k >= 0 && k != b && (f->level[row][k] > v || (f->level[row][k] == v && k < b))) return 0;
    for (int d = 1; d <= AROUND_T; d++) {
        const float *before = f->level[(row + FRAMES - d) % FRAMES], *after = f->level[(row + d) % FRAMES];
        for (int k = b < AROUND_F ? 0 : b - AROUND_F; k <= b + AROUND_F; k++)
            if (before[k] >= v || after[k] > v) return 0;
    }
    return 1;
}

/* Takes n samples; writes up to max points and returns how many. *frames: how many frames so far. */
int finder_feed(Finder *f, const int16_t *samples, int n, uint32_t *at, uint16_t *bins, int max, uint32_t *frames) {
    int found = 0;
    float re[SIZE], im[SIZE];
    while (n > 0) {
        int take = HOP - f->have < n ? HOP - f->have : n;
        memmove(f->tail, f->tail + take, (SIZE - take) * sizeof *f->tail);
        memcpy(f->tail + SIZE - take, samples, take * sizeof *samples);
        samples += take; n -= take; f->have += take;
        if (f->have < HOP) break;
        f->have = 0;
        for (int i = 0; i < SIZE; i++) re[i] = f->tail[i] * f->window[i];
        memset(im, 0, sizeof im);
        fft(f, re, im);
        int row = f->frame % FRAMES;
        float quick = f->frame < 60 ? 0.1f : 0.008f;                  /* settles in a second, then 2 s */
        for (int b = 0; b <= HIGH + AROUND_F; b++) {
            float v = logf(re[b] * re[b] + im[b] * im[b] + expf(FAINT));
            if (b <= HIGH) f->stands_out[row][b] = b >= LOW && v > f->usual[b] + OVER && v > FAINT + 1;
            f->usual[b] += (v - f->usual[b]) * (f->frame ? quick : 1.0f);
            f->level[row][b] = v;
        }
        f->frame++;
        if (f->frame >= FRAMES) {
            int middle = (row + FRAMES - AROUND_T) % FRAMES;
            for (int b = LOW; b <= HIGH && found < max; b++)
                if (f->stands_out[middle][b] && is_peak(f, middle, b)) {
                    at[found] = f->frame - 1 - AROUND_T;
                    bins[found++] = b;
                }
        }
    }
    *frames = f->frame;
    return found;
}
