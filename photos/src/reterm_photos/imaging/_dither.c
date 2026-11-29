/* Fast C99 serpentine error-diffusion ditherer using a 64x64x64 Oklab LUT.
 *
 * Supports Floyd-Steinberg (kernel_id=0) and Atkinson (kernel_id=1) with
 * per-channel error damping and clamping to prevent out-of-gamut runaway
 * on 6-pigment Spectra 6 panels.
 */

#include <stdint.h>
#include <stdlib.h>
#include <string.h>

static inline float clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

int dither_serpentine(
    const uint8_t *rgb,
    int width,
    int height,
    const uint8_t *lut64,
    const float *palette_rgb,
    int kernel_id,
    float error_clamp,
    float error_damping,
    uint8_t *out_indices
) {
    if (!rgb || !lut64 || !palette_rgb || !out_indices || width <= 0 || height <= 0) {
        return -1;
    }

    const int stride = (width + 4) * 3;
    float *row0 = (float *)calloc((size_t)stride, sizeof(float));
    float *row1 = (float *)calloc((size_t)stride, sizeof(float));
    float *row2 = (float *)calloc((size_t)stride, sizeof(float));
    if (!row0 || !row1 || !row2) {
        free(row0);
        free(row1);
        free(row2);
        return -2;
    }

    const float max_err = clampf(error_clamp, 0.0f, 1.0f) * 255.0f;
    const float damp = clampf(error_damping, 0.0f, 1.0f);

    for (int y = 0; y < height; ++y) {
        const int reverse = (y & 1);
        const int dir = reverse ? -1 : 1;
        const size_t row_off = (size_t)y * (size_t)width;

        for (int step = 0; step < width; ++step) {
            const int x = reverse ? (width - 1 - step) : step;
            const size_t px = row_off + (size_t)x;
            const size_t rgb_off = px * 3;
            const int err_idx = (x + 2) * 3;

            const float cr = clampf((float)rgb[rgb_off + 0] + row0[err_idx + 0], 0.0f, 255.0f);
            const float cg = clampf((float)rgb[rgb_off + 1] + row0[err_idx + 1], 0.0f, 255.0f);
            const float cb = clampf((float)rgb[rgb_off + 2] + row0[err_idx + 2], 0.0f, 255.0f);

            const int ir = ((int)(cr + 0.5f)) >> 2;
            const int ig = ((int)(cg + 0.5f)) >> 2;
            const int ib = ((int)(cb + 0.5f)) >> 2;
            const int lut_idx = ((ir > 63 ? 63 : ir) << 12)
                              | ((ig > 63 ? 63 : ig) << 6)
                              |  (ib > 63 ? 63 : ib);

            const uint8_t selected = lut64[lut_idx];
            out_indices[px] = selected;

            const int p_off = (int)selected * 3;
            const float er = clampf((cr - palette_rgb[p_off + 0]) * damp, -max_err, max_err);
            const float eg = clampf((cg - palette_rgb[p_off + 1]) * damp, -max_err, max_err);
            const float eb = clampf((cb - palette_rgb[p_off + 2]) * damp, -max_err, max_err);

            if (kernel_id == 1) {
                /* Atkinson: 6 neighbors * 1/8 = 75% diffused */
                const float w = 0.125f;
                const float wr = er * w;
                const float wg = eg * w;
                const float wb = eb * w;

                int t;
                t = (x + dir + 2) * 3;
                row0[t + 0] += wr; row0[t + 1] += wg; row0[t + 2] += wb;

                t = (x + 2 * dir + 2) * 3;
                row0[t + 0] += wr; row0[t + 1] += wg; row0[t + 2] += wb;

                t = (x - dir + 2) * 3;
                row1[t + 0] += wr; row1[t + 1] += wg; row1[t + 2] += wb;

                t = (x + 2) * 3;
                row1[t + 0] += wr; row1[t + 1] += wg; row1[t + 2] += wb;

                t = (x + dir + 2) * 3;
                row1[t + 0] += wr; row1[t + 1] += wg; row1[t + 2] += wb;

                t = (x + 2) * 3;
                row2[t + 0] += wr; row2[t + 1] += wg; row2[t + 2] += wb;
            } else {
                /* Floyd-Steinberg: 7/16, 3/16, 5/16, 1/16 */
                int t;
                t = (x + dir + 2) * 3;
                row0[t + 0] += er * (7.0f / 16.0f);
                row0[t + 1] += eg * (7.0f / 16.0f);
                row0[t + 2] += eb * (7.0f / 16.0f);

                t = (x - dir + 2) * 3;
                row1[t + 0] += er * (3.0f / 16.0f);
                row1[t + 1] += eg * (3.0f / 16.0f);
                row1[t + 2] += eb * (3.0f / 16.0f);

                t = (x + 2) * 3;
                row1[t + 0] += er * (5.0f / 16.0f);
                row1[t + 1] += eg * (5.0f / 16.0f);
                row1[t + 2] += eb * (5.0f / 16.0f);

                t = (x + dir + 2) * 3;
                row1[t + 0] += er * (1.0f / 16.0f);
                row1[t + 1] += eg * (1.0f / 16.0f);
                row1[t + 2] += eb * (1.0f / 16.0f);
            }
        }

        float *tmp = row0;
        row0 = row1;
        row1 = row2;
        row2 = tmp;
        memset(row2, 0, (size_t)stride * sizeof(float));
    }

    free(row0);
    free(row1);
    free(row2);
    return 0;
}
