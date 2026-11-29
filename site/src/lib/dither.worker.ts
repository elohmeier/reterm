// Quantizes an RGBA frame to the target device's pigments and packs it into
// the firmware's GxEPD2 wire format: two 4-bit palette indices per byte for
// color panels (first pixel in the high nibble), or eight 1-bit pixels per
// byte for monochrome panels (bit set = white, MSB is the leftmost pixel).
//
// Inking families sharing this one pass:
// - diffusion: Floyd–Steinberg / Atkinson / Jarvis serpentine error diffusion
//   (Oklab 64^3 LUT matching + per-channel error damping/clamping on color panels)
// - grain: Yliluoma-style 3-ink barycentric blue-noise dithering (32x32 Ulichney
//   void-and-cluster matrix + 32^3 Oklab best-triple LUT)
// - ordered: Bayer 8×8 / 4×4 / 2×2 threshold matrices
// - screen: rotated halftone dot / line / crosshatch screens (pitch + angle)
// - engrave: luminance-adaptive hatching that follows image contours
// - photocopy: hard threshold with hash-noise grain
// - flat: nearest ink (Oklab on color panels)
// Screens, engraving, and photocopy are AM-style: they draw with black and
// white only (palette indices 0 and 1), which both panels share.
//
// An optional tone mask (128 = neutral) dodges/burns luminance before
// quantization, and an optional zone mask switches marked pixels to a second
// inking so one design can mix two styles.
import type { InkingId, InkingParams, Packing } from './devices';

type Job = {
  rgba: ArrayBuffer;
  width: number;
  height: number;
  inking: InkingId;
  params: InkingParams;
  palette: [number, number, number][];
  packing: Packing;
  wantPacked: boolean;
  tone?: ArrayBuffer | null;
  zone?: ArrayBuffer | null;
  zoneInking?: InkingId | null;
};

type Kind = 'diffusion' | 'grain' | 'ordered' | 'screen' | 'engrave' | 'photocopy' | 'flat';

function kindOf(id: InkingId): Kind {
  if (id === 'floyd' || id === 'atkinson' || id === 'jarvis') return 'diffusion';
  if (id === 'grain') return 'grain';
  if (id === 'bayer' || id === 'bayer4' || id === 'bayer2') return 'ordered';
  if (id === 'dot' || id === 'line' || id === 'cross') return 'screen';
  if (id === 'engrave') return 'engrave';
  if (id === 'photocopy') return 'photocopy';
  return 'flat';
}

// Error-diffusion kernels as [dx, dy, weight]. dx is mirrored on
// right-to-left rows (serpentine scanning hides directional worm artifacts).
const KERNELS: Record<string, [number, number, number][]> = {
  floyd: [
    [1, 0, 7 / 16],
    [-1, 1, 3 / 16],
    [0, 1, 5 / 16],
    [1, 1, 1 / 16]
  ],
  atkinson: [
    [1, 0, 1 / 8],
    [2, 0, 1 / 8],
    [-1, 1, 1 / 8],
    [0, 1, 1 / 8],
    [1, 1, 1 / 8],
    [0, 2, 1 / 8]
  ],
  jarvis: [
    [1, 0, 7 / 48],
    [2, 0, 5 / 48],
    [-2, 1, 3 / 48],
    [-1, 1, 5 / 48],
    [0, 1, 7 / 48],
    [1, 1, 5 / 48],
    [2, 1, 3 / 48],
    [-2, 2, 1 / 48],
    [-1, 2, 3 / 48],
    [0, 2, 5 / 48],
    [1, 2, 3 / 48],
    [2, 2, 1 / 48]
  ]
};

// prettier-ignore
const BAYER8 = [
  0, 32, 8, 40, 2, 34, 10, 42,
  48, 16, 56, 24, 50, 18, 58, 26,
  12, 44, 4, 36, 14, 46, 6, 38,
  60, 28, 52, 20, 62, 30, 54, 22,
  3, 35, 11, 43, 1, 33, 9, 41,
  51, 19, 59, 27, 49, 17, 57, 25,
  15, 47, 7, 39, 13, 45, 5, 37,
  63, 31, 55, 23, 61, 29, 53, 21,
];
// prettier-ignore
const BAYER4 = [
  0, 8, 2, 10,
  12, 4, 14, 6,
  3, 11, 1, 9,
  15, 7, 13, 5,
];
const BAYER2 = [0, 2, 3, 1];
const BAYER_SPREAD = 96;

// 32x32 void-and-cluster (Ulichney) toroidal blue-noise threshold matrix
// (from Seeed E1004_SDcard_Slideshow/dither.cpp). Aperiodic dot distribution
// avoids Bayer cross-hatch and error-diffusion directional worms.
// prettier-ignore
const BLUE_NOISE_32 = new Uint8Array([
  28, 154, 73, 132, 150, 212, 80, 38, 195, 58, 247, 10, 197, 217, 29, 253,
  139, 203, 10, 246, 142, 225, 87, 202, 56, 101, 243, 75, 160, 4, 208, 89,
  119, 216, 105, 36, 231, 1, 186, 161, 20, 133, 175, 106, 69, 163, 90, 57,
  160, 38, 86, 213, 21, 164, 40, 118, 228, 156, 36, 125, 219, 58, 138, 169,
  11, 57, 246, 172, 95, 67, 127, 99, 232, 79, 211, 45, 225, 140, 0, 207,
  105, 230, 183, 114, 61, 192, 254, 70, 180, 8, 206, 88, 183, 103, 40, 228,
  181, 200, 124, 18, 194, 153, 248, 44, 204, 5, 151, 122, 22, 242, 178, 126,
  23, 70, 149, 45, 132, 92, 12, 146, 96, 137, 51, 249, 21, 143, 241, 79,
  101, 147, 43, 83, 227, 53, 26, 179, 118, 57, 255, 191, 76, 97, 53, 218,
  169, 250, 11, 203, 234, 157, 215, 35, 233, 197, 116, 167, 70, 201, 162, 26,
  222, 69, 241, 162, 130, 104, 220, 142, 83, 170, 102, 37, 160, 198, 115, 32,
  79, 129, 98, 172, 27, 76, 110, 187, 64, 21, 81, 225, 0, 117, 53, 129,
  9, 206, 32, 188, 4, 201, 71, 15, 198, 236, 18, 134, 221, 7, 233, 152,
  186, 48, 226, 63, 120, 244, 49, 167, 130, 246, 147, 42, 211, 88, 254, 172,
  85, 140, 116, 93, 59, 151, 245, 123, 43, 153, 65, 179, 48, 121, 67, 89,
  244, 3, 210, 144, 190, 13, 208, 95, 5, 177, 100, 185, 128, 155, 36, 193,
  236, 45, 177, 251, 217, 24, 169, 89, 224, 107, 213, 81, 242, 155, 205, 26,
  136, 163, 110, 35, 87, 161, 124, 229, 72, 217, 28, 59, 238, 12, 105, 62,
  153, 214, 19, 73, 135, 106, 51, 184, 1, 131, 24, 199, 103, 13, 174, 98,
  216, 55, 76, 197, 252, 60, 31, 145, 46, 159, 119, 200, 78, 166, 226, 124,
  2, 98, 121, 168, 39, 208, 238, 75, 155, 251, 166, 41, 129, 59, 253, 38,
  123, 181, 236, 23, 131, 178, 104, 241, 190, 90, 249, 17, 141, 208, 31, 183,
  248, 56, 202, 232, 148, 8, 118, 193, 33, 63, 93, 188, 233, 146, 194, 78,
  224, 11, 145, 91, 219, 4, 205, 78, 12, 135, 41, 173, 108, 48, 93, 72,
  170, 140, 22, 86, 65, 176, 95, 141, 213, 112, 222, 18, 76, 113, 2, 160,
  102, 50, 173, 116, 68, 151, 43, 168, 115, 232, 195, 67, 216, 240, 136, 199,
  40, 220, 107, 190, 254, 32, 227, 52, 13, 179, 150, 46, 174, 214, 34, 239,
  129, 205, 245, 30, 193, 234, 125, 224, 60, 29, 150, 84, 7, 161, 21, 112,
  82, 6, 165, 47, 121, 154, 201, 72, 243, 84, 127, 249, 101, 139, 54, 177,
  66, 17, 82, 158, 52, 97, 20, 82, 211, 177, 106, 252, 122, 188, 64, 232,
  126, 247, 143, 213, 77, 23, 108, 133, 164, 34, 202, 8, 69, 191, 222, 92,
  145, 188, 111, 210, 137, 255, 184, 159, 138, 14, 52, 200, 36, 97, 150, 203,
  176, 62, 94, 16, 170, 240, 186, 4, 223, 104, 56, 230, 157, 24, 120, 6,
  250, 42, 227, 25, 74, 1, 112, 37, 242, 77, 220, 134, 168, 223, 19, 49,
  104, 30, 191, 229, 132, 41, 92, 63, 196, 144, 181, 122, 95, 242, 73, 209,
  163, 132, 99, 176, 148, 219, 198, 62, 100, 187, 113, 3, 61, 81, 244, 139,
  212, 239, 152, 53, 109, 215, 158, 250, 32, 80, 15, 215, 42, 175, 148, 50,
  87, 16, 64, 239, 49, 90, 128, 229, 151, 27, 164, 247, 205, 119, 183, 8,
  67, 120, 86, 0, 184, 72, 15, 138, 113, 226, 163, 65, 196, 29, 108, 189,
  230, 171, 207, 115, 192, 30, 168, 9, 54, 235, 90, 43, 146, 28, 98, 157,
  196, 37, 173, 209, 128, 238, 100, 204, 174, 48, 94, 255, 136, 85, 237, 22,
  121, 39, 141, 12, 158, 245, 80, 212, 117, 195, 138, 71, 193, 231, 54, 221,
  17, 139, 254, 58, 22, 166, 34, 60, 235, 3, 152, 118, 13, 210, 143, 69,
  217, 93, 251, 75, 105, 44, 134, 180, 68, 18, 221, 109, 10, 161, 127, 80,
  181, 109, 91, 148, 221, 111, 189, 87, 127, 192, 219, 39, 173, 55, 184, 1,
  156, 197, 54, 176, 231, 194, 20, 100, 248, 165, 38, 182, 252, 94, 33, 240,
  50, 228, 9, 201, 77, 47, 249, 142, 25, 66, 106, 79, 245, 124, 91, 241,
  114, 29, 130, 6, 146, 66, 215, 154, 51, 125, 85, 149, 56, 207, 172, 144,
  209, 70, 162, 35, 126, 155, 7, 211, 169, 239, 156, 200, 25, 216, 164, 44,
  206, 84, 185, 225, 111, 33, 86, 227, 0, 191, 237, 23, 131, 73, 5, 99,
  26, 186, 113, 247, 179, 226, 99, 74, 117, 46, 10, 135, 62, 109, 11, 71,
  137, 235, 61, 96, 167, 203, 142, 116, 170, 71, 204, 111, 223, 187, 246, 122,
  231, 135, 52, 91, 16, 61, 198, 30, 182, 214, 96, 178, 233, 152, 189, 250,
  171, 16, 153, 41, 253, 19, 55, 243, 31, 103, 46, 159, 17, 89, 42, 156,
  85, 2, 194, 218, 149, 110, 134, 243, 147, 57, 253, 31, 83, 45, 126, 88,
  35, 112, 218, 190, 74, 128, 182, 83, 210, 136, 235, 65, 178, 140, 218, 58,
  175, 244, 68, 166, 27, 234, 44, 88, 3, 125, 159, 107, 196, 222, 20, 202,
  228, 59, 133, 2, 108, 162, 223, 14, 154, 185, 5, 96, 255, 27, 114, 204,
  102, 143, 34, 123, 82, 206, 158, 187, 229, 75, 207, 14, 137, 60, 165, 102,
  147, 182, 84, 209, 237, 33, 97, 63, 115, 40, 224, 120, 199, 77, 165, 14,
  47, 212, 94, 238, 174, 15, 64, 103, 25, 171, 49, 237, 180, 78, 234, 7,
  47, 240, 28, 157, 50, 195, 145, 248, 214, 81, 167, 55, 144, 39, 230, 131,
  251, 180, 9, 199, 51, 114, 252, 141, 220, 119, 92, 149, 37, 110, 130, 189,
  74, 117, 175, 101, 68, 123, 6, 171, 24, 133, 192, 19, 236, 107, 185, 66,
]);

const ORDERED: Partial<Record<InkingId, { matrix: number[]; size: number }>> = {
  bayer: { matrix: BAYER8, size: 8 },
  bayer4: { matrix: BAYER4, size: 4 },
  bayer2: { matrix: BAYER2, size: 2 }
};

// ---- Oklab perceptual matching + 3-ink barycentric LUTs ----

const SRGB_TO_LIN = new Float32Array(256);
for (let i = 0; i < 256; i += 1) {
  const s = i / 255;
  SRGB_TO_LIN[i] = s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
}

function srgbToLinear(v: number): number {
  const s = v <= 0 ? 0 : v >= 255 ? 1 : v / 255;
  return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
}

function linearToOklab(r: number, g: number, b: number): [number, number, number] {
  const l = Math.cbrt(Math.max(0, 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b));
  const m = Math.cbrt(Math.max(0, 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b));
  const s = Math.cbrt(Math.max(0, 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b));
  return [
    0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
    1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
    0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s
  ];
}

function paletteKey(palette: [number, number, number][]): string {
  return palette.map((c) => c.join(',')).join(';');
}

const oklabLutCache = new Map<string, Uint8Array>();

/** 64×64×64 Oklab nearest-ink LUT (L weighted 1.15×, matching reterm-photos). */
function getOklabLut(palette: [number, number, number][]): Uint8Array {
  const key = paletteKey(palette);
  const cached = oklabLutCache.get(key);
  if (cached) return cached;

  const palLab = palette.map(([r, g, b]) =>
    linearToOklab(srgbToLinear(r), srgbToLinear(g), srgbToLinear(b))
  );
  const levels = new Float32Array(64);
  for (let i = 0; i < 64; i += 1) levels[i] = srgbToLinear(Math.min(255, i * 4 + 1.5));

  const lut = new Uint8Array(64 * 64 * 64);
  let idx = 0;
  for (let ri = 0; ri < 64; ri += 1) {
    const lr = levels[ri];
    for (let gi = 0; gi < 64; gi += 1) {
      const lg = levels[gi];
      for (let bi = 0; bi < 64; bi += 1) {
        const [L, a, b] = linearToOklab(lr, lg, levels[bi]);
        let best = 0;
        let bestD = Number.POSITIVE_INFINITY;
        for (let p = 0; p < palLab.length; p += 1) {
          const dL = L - palLab[p][0];
          const da = a - palLab[p][1];
          const db = b - palLab[p][2];
          const d = 1.15 * dL * dL + da * da + db * db;
          if (d < bestD) {
            bestD = d;
            best = p;
          }
        }
        lut[idx++] = best;
      }
    }
  }
  oklabLutCache.set(key, lut);
  return lut;
}

/** Closest point of triangle ABC to P in linear RGB, returned as barycentric weights. */
function closestInTriangle(
  ax: number, ay: number, az: number,
  bx: number, by: number, bz: number,
  cx: number, cy: number, cz: number,
  px: number, py: number, pz: number,
  out: Float32Array
): void {
  const v0x = bx - ax, v0y = by - ay, v0z = bz - az;
  const v1x = cx - ax, v1y = cy - ay, v1z = cz - az;
  const v2x = px - ax, v2y = py - ay, v2z = pz - az;

  const d00 = v0x * v0x + v0y * v0y + v0z * v0z;
  const d01 = v0x * v1x + v0y * v1y + v0z * v1z;
  const d11 = v1x * v1x + v1y * v1y + v1z * v1z;
  const d20 = v2x * v0x + v2y * v0y + v2z * v0z;
  const d21 = v2x * v1x + v2y * v1y + v2z * v1z;
  const denom = d00 * d11 - d01 * d01;

  if (Math.abs(denom) > 1e-8) {
    const v = (d11 * d20 - d01 * d21) / denom;
    const w = (d00 * d21 - d01 * d20) / denom;
    const u = 1 - v - w;
    if (u >= 0 && v >= 0 && w >= 0) {
      out[0] = u;
      out[1] = v;
      out[2] = w;
      return;
    }
  }

  // Outside the triangle: clamp to the closest edge (AB, BC, or CA).
  let best = Number.POSITIVE_INFINITY;
  let bu = 1, bv = 0, bw = 0;

  const edges: [number, number, number, number, number, number, number, number][] = [
    [ax, ay, az, bx, by, bz, 0, 1],
    [bx, by, bz, cx, cy, cz, 1, 2],
    [cx, cy, cz, ax, ay, az, 2, 0]
  ];
  for (let e = 0; e < 3; e += 1) {
    const [x0, y0, z0, x1, y1, z1, i0, i1] = edges[e];
    const dx = x1 - x0, dy = y1 - y0, dz = z1 - z0;
    const len2 = dx * dx + dy * dy + dz * dz;
    let t = 0;
    if (len2 > 1e-8) {
      t = ((px - x0) * dx + (py - y0) * dy + (pz - z0) * dz) / len2;
      if (t < 0) t = 0;
      else if (t > 1) t = 1;
    }
    const mx = x0 + dx * t - px;
    const my = y0 + dy * t - py;
    const mz = z0 + dz * t - pz;
    const d = mx * mx + my * my + mz * mz;
    if (d < best) {
      best = d;
      bu = bv = bw = 0;
      if (i0 === 0) bu = 1 - t; else if (i0 === 1) bv = 1 - t; else bw = 1 - t;
      if (i1 === 0) bu = t; else if (i1 === 1) bv = t; else bw = t;
    }
  }
  out[0] = bu;
  out[1] = bv;
  out[2] = bw;
}

type TripleCache = {
  lut: Uint8Array; // 32^3 * 3 bytes: [a, b, c] pigment indices per 5-bit sRGB cell
  palLin: Float32Array; // N * 3 linear RGB values
};

const tripleLutCache = new Map<string, TripleCache>();

function getTripleCache(palette: [number, number, number][]): TripleCache {
  const key = paletteKey(palette);
  const cached = tripleLutCache.get(key);
  if (cached) return cached;

  const n = palette.length;
  const palLin = new Float32Array(n * 3);
  for (let i = 0; i < n; i += 1) {
    palLin[i * 3] = srgbToLinear(palette[i][0]);
    palLin[i * 3 + 1] = srgbToLinear(palette[i][1]);
    palLin[i * 3 + 2] = srgbToLinear(palette[i][2]);
  }

  const combos: [number, number, number][] = [];
  for (let a = 0; a < n; a += 1) {
    for (let b = a + 1; b < n; b += 1) {
      for (let c = b + 1; c < n; c += 1) {
        combos.push([a, b, c]);
      }
    }
  }

  const levels = new Float32Array(32);
  for (let i = 0; i < 32; i += 1) levels[i] = srgbToLinear((i * 255) / 31);

  const lut = new Uint8Array(32 * 32 * 32 * 3);
  const wBuf = new Float32Array(3);
  let outIdx = 0;
  for (let ri = 0; ri < 32; ri += 1) {
    const pr = levels[ri];
    for (let gi = 0; gi < 32; gi += 1) {
      const pg = levels[gi];
      for (let bi = 0; bi < 32; bi += 1) {
        const pb = levels[bi];
        const [pL, pa, pB] = linearToOklab(pr, pg, pb);
        let bestD = Number.POSITIVE_INFINITY;
        let ba = 0, bb = 1, bc = Math.min(2, n - 1);
        for (let k = 0; k < combos.length; k += 1) {
          const [ca, cb, cc] = combos[k];
          const ao = ca * 3, bo = cb * 3, co = cc * 3;
          closestInTriangle(
            palLin[ao], palLin[ao + 1], palLin[ao + 2],
            palLin[bo], palLin[bo + 1], palLin[bo + 2],
            palLin[co], palLin[co + 1], palLin[co + 2],
            pr, pg, pb, wBuf
          );
          const mr = wBuf[0] * palLin[ao] + wBuf[1] * palLin[bo] + wBuf[2] * palLin[co];
          const mg = wBuf[0] * palLin[ao + 1] + wBuf[1] * palLin[bo + 1] + wBuf[2] * palLin[co + 1];
          const mb = wBuf[0] * palLin[ao + 2] + wBuf[1] * palLin[bo + 2] + wBuf[2] * palLin[co + 2];
          const [mL, ma, mB] = linearToOklab(mr, mg, mb);
          const dL = mL - pL;
          const da = ma - pa;
          const db = mB - pB;
          const d = 1.15 * dL * dL + da * da + db * db;
          if (d < bestD) {
            bestD = d;
            ba = ca;
            bb = cb;
            bc = cc;
          }
        }
        lut[outIdx++] = ba;
        lut[outIdx++] = bb;
        lut[outIdx++] = bc;
      }
    }
  }
  const entry = { lut, palLin };
  tripleLutCache.set(key, entry);
  return entry;
}

/** Deterministic per-pixel noise in [0, 1) so proofs are stable across runs. */
function hashNoise(x: number, y: number): number {
  let h = (x * 374761393 + y * 668265263) | 0;
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  h ^= h >>> 16;
  return (h >>> 0) / 4294967296;
}

const TAU = Math.PI * 2;

type Field = { c2: Float32Array; s2: Float32Array; gw: number; gh: number; block: number };

/**
 * Contour orientation for the etching screen, on a coarse grid: Sobel
 * gradients of the downsampled luminance, accumulated as doubled-angle
 * vectors (so opposite gradients reinforce instead of canceling), then box
 * blurred into a smooth flow field.
 */
function orientationField(source: Uint8ClampedArray, width: number, height: number): Field {
  const block = 8;
  const gw = Math.max(3, Math.ceil(width / block));
  const gh = Math.max(3, Math.ceil(height / block));
  const small = new Float32Array(gw * gh);
  const counts = new Float32Array(gw * gh);
  for (let y = 0; y < height; y += 1) {
    const gy = Math.min(gh - 1, (y / block) | 0);
    for (let x = 0; x < width; x += 1) {
      const pixel = (y * width + x) * 4;
      const luma =
        source[pixel] * 0.299 + source[pixel + 1] * 0.587 + source[pixel + 2] * 0.114;
      const cell = gy * gw + Math.min(gw - 1, (x / block) | 0);
      small[cell] += luma;
      counts[cell] += 1;
    }
  }
  for (let cell = 0; cell < small.length; cell += 1) {
    if (counts[cell] > 0) small[cell] /= counts[cell];
  }

  const c2 = new Float32Array(gw * gh);
  const s2 = new Float32Array(gw * gh);
  for (let gy = 1; gy < gh - 1; gy += 1) {
    for (let gx = 1; gx < gw - 1; gx += 1) {
      const at = (dx: number, dy: number) => small[(gy + dy) * gw + gx + dx];
      const dx =
        at(1, -1) + 2 * at(1, 0) + at(1, 1) - (at(-1, -1) + 2 * at(-1, 0) + at(-1, 1));
      const dy =
        at(-1, 1) + 2 * at(0, 1) + at(1, 1) - (at(-1, -1) + 2 * at(0, -1) + at(1, -1));
      const magnitude = Math.hypot(dx, dy);
      if (magnitude < 1) continue;
      const theta = Math.atan2(dy, dx);
      const cell = gy * gw + gx;
      c2[cell] = magnitude * Math.cos(2 * theta);
      s2[cell] = magnitude * Math.sin(2 * theta);
    }
  }

  // Two separable box-blur passes, radius 2, on both components (in place).
  const radius = 2;
  for (let pass = 0; pass < 2; pass += 1) {
    for (const grid of [c2, s2]) {
      const buffer = new Float32Array(gw * gh);
      for (let gy = 0; gy < gh; gy += 1) {
        for (let gx = 0; gx < gw; gx += 1) {
          let sum = 0;
          let n = 0;
          for (let k = -radius; k <= radius; k += 1) {
            const sx = gx + k;
            if (sx < 0 || sx >= gw) continue;
            sum += grid[gy * gw + sx];
            n += 1;
          }
          buffer[gy * gw + gx] = sum / n;
        }
      }
      for (let gx = 0; gx < gw; gx += 1) {
        for (let gy = 0; gy < gh; gy += 1) {
          let sum = 0;
          let n = 0;
          for (let k = -radius; k <= radius; k += 1) {
            const sy = gy + k;
            if (sy < 0 || sy >= gh) continue;
            sum += buffer[sy * gw + gx];
            n += 1;
          }
          grid[gy * gw + gx] = sum / n;
        }
      }
    }
  }
  return { c2, s2, gw, gh, block };
}

/** Bilinear sample of the doubled-angle field; returns the stripe direction. */
function stripeAngle(field: Field, x: number, y: number): number {
  const fx = Math.min(field.gw - 1.001, Math.max(0, x / field.block - 0.5));
  const fy = Math.min(field.gh - 1.001, Math.max(0, y / field.block - 0.5));
  const x0 = fx | 0;
  const y0 = fy | 0;
  const tx = fx - x0;
  const ty = fy - y0;
  const index = y0 * field.gw + x0;
  const lerp = (grid: Float32Array) =>
    grid[index] * (1 - tx) * (1 - ty) +
    grid[index + 1] * tx * (1 - ty) +
    grid[index + field.gw] * (1 - tx) * ty +
    grid[index + field.gw + 1] * tx * ty;
  const c2 = lerp(field.c2);
  const s2 = lerp(field.s2);
  // Weak gradients fall back to a classic 45° burin stroke.
  if (c2 * c2 + s2 * s2 < 0.25) return Math.PI / 4;
  // Perpendicular to the gradient = along the contour.
  return 0.5 * Math.atan2(s2, c2) + Math.PI / 2;
}

self.onmessage = (event: MessageEvent<Job>) => {
  const { rgba, width, height, inking, palette, packing, wantPacked } = event.data;
  const params: InkingParams = event.data.params ?? {
    pitch: 8,
    angle: 45,
    threshold: 0.5,
    grain: 0.35
  };
  const tone = event.data.tone ? new Uint8Array(event.data.tone) : null;
  const zone = event.data.zone ? new Uint8Array(event.data.zone) : null;
  const zoneInking = zone ? (event.data.zoneInking ?? inking) : inking;
  const source = new Uint8ClampedArray(rgba);
  const preview = new Uint8ClampedArray(source.length);
  const packed = new Uint8Array(packing === '1bpp' ? (width * height) / 8 : (width * height) / 2);

  const mainKind = kindOf(inking);
  const zoneKind = kindOf(zoneInking);
  const field =
    mainKind === 'engrave' || zoneKind === 'engrave'
      ? orientationField(source, width, height)
      : null;

  const isColor = palette.length > 2;
  const oklabLut = isColor ? getOklabLut(palette) : null;
  const tripleCache =
    isColor && (mainKind === 'grain' || zoneKind === 'grain') ? getTripleCache(palette) : null;
  const baryWeights = new Float32Array(3);

  const pitch = Math.max(3, params.pitch);
  const angleRadians = (params.angle * Math.PI) / 180;
  const cosA = Math.cos(angleRadians);
  const sinA = Math.sin(angleRadians);
  const grainAmp = params.grain * 160;
  const copyThreshold = params.threshold * 255;

  // Three rolling error rows with a two-pixel apron so kernels never bounds-check.
  const rowSize = (width + 4) * 3;
  const rows = [new Float32Array(rowSize), new Float32Array(rowSize), new Float32Array(rowSize)];
  const anyDiffusion = mainKind === 'diffusion' || zoneKind === 'diffusion';
  const maxColorErr = 0.85 * 255;
  const progressStep = Math.max(1, Math.floor(height / 10));

  for (let y = 0; y < height; y += 1) {
    const reverse = anyDiffusion && (y & 1) === 1;
    const bnRow = (y & 31) * 32;
    for (let step = 0; step < width; step += 1) {
      const x = reverse ? width - 1 - step : step;
      const linear = y * width + x;
      const pixel = linear * 4;
      const errorIndex = (x + 2) * 3;

      const bias = tone ? (tone[linear] - 128) * 1.15 : 0;
      let red = source[pixel] + bias;
      let green = source[pixel + 1] + bias;
      let blue = source[pixel + 2] + bias;

      const styleId = zone && zone[linear] > 127 ? zoneInking : inking;
      const kind = zone && zone[linear] > 127 ? zoneKind : mainKind;
      const kernel = kind === 'diffusion' ? KERNELS[styleId] : undefined;

      let selected: number;
      if (kind === 'screen' || kind === 'engrave' || kind === 'photocopy') {
        // AM-style screens draw in pure black and white from luminance.
        const clampedRed = red < 0 ? 0 : red > 255 ? 255 : red;
        const clampedGreen = green < 0 ? 0 : green > 255 ? 255 : green;
        const clampedBlue = blue < 0 ? 0 : blue > 255 ? 255 : blue;
        const gray = clampedRed * 0.299 + clampedGreen * 0.587 + clampedBlue * 0.114;
        let black = false;
        if (kind === 'photocopy') {
          black = gray + (hashNoise(x, y) - 0.5) * grainAmp < copyThreshold;
        } else if (kind === 'engrave' && field) {
          if (gray <= 240) {
            const theta = stripeAngle(field, x, y);
            const darkness = 1 - gray / 255;
            const stripe = (x * Math.cos(theta) + y * Math.sin(theta)) / pitch;
            const phase = stripe - Math.floor(stripe);
            const coverage = Math.min(1, darkness * 1.3);
            if (Math.abs(2 * phase - 1) < coverage) black = true;
            else if (darkness > 0.55) {
              const crossStripe =
                (x * -Math.sin(theta) + y * Math.cos(theta)) / pitch;
              const crossPhase = crossStripe - Math.floor(crossStripe);
              const crossCoverage = Math.min(1, (darkness - 0.55) * 2.4);
              if (Math.abs(2 * crossPhase - 1) < crossCoverage) black = true;
            }
          }
        } else {
          const u = (x * cosA + y * sinA) / pitch;
          const v = (-x * sinA + y * cosA) / pitch;
          let threshold: number;
          if (styleId === 'dot') {
            threshold = ((Math.cos(u * TAU) + Math.cos(v * TAU)) / 4 + 0.5) * 255;
          } else if (styleId === 'line') {
            threshold = (Math.cos(u * TAU) / 2 + 0.5) * 255;
          } else {
            threshold =
              Math.max(Math.cos(u * TAU), Math.cos(v * TAU)) * 0.5 * 255 + 127.5;
          }
          black = gray < threshold;
        }
        selected = black ? 0 : 1;
      } else if (kind === 'grain') {
        const cr = red < 0 ? 0 : red > 255 ? 255 : red;
        const cg = green < 0 ? 0 : green > 255 ? 255 : green;
        const cb = blue < 0 ? 0 : blue > 255 ? 255 : blue;
        const th = BLUE_NOISE_32[bnRow + (x & 31)];
        if (tripleCache) {
          const r8 = (cr + 0.5) | 0;
          const g8 = (cg + 0.5) | 0;
          const b8 = (cb + 0.5) | 0;
          const cell = (((r8 >> 3) << 10) | ((g8 >> 3) << 5) | (b8 >> 3)) * 3;
          let i0 = tripleCache.lut[cell];
          let i1 = tripleCache.lut[cell + 1];
          let i2 = tripleCache.lut[cell + 2];
          const pl = tripleCache.palLin;
          const ao = i0 * 3, bo = i1 * 3, co = i2 * 3;
          closestInTriangle(
            pl[ao], pl[ao + 1], pl[ao + 2],
            pl[bo], pl[bo + 1], pl[bo + 2],
            pl[co], pl[co + 1], pl[co + 2],
            SRGB_TO_LIN[r8], SRGB_TO_LIN[g8], SRGB_TO_LIN[b8],
            baryWeights
          );
          let w0 = baryWeights[0], w1 = baryWeights[1], w2 = baryWeights[2];
          // Sort descending by weight so the dominant ink anchors the low threshold band.
          if (w1 > w0) { const tw = w0; w0 = w1; w1 = tw; const ti = i0; i0 = i1; i1 = ti; }
          if (w2 > w0) { const tw = w0; w0 = w2; w2 = tw; const ti = i0; i0 = i2; i2 = ti; }
          if (w2 > w1) { const tw = w1; w1 = w2; w2 = tw; const ti = i1; i1 = i2; i2 = ti; }
          const t1 = Math.round(w0 * 256);
          const t2 = Math.round((w0 + w1) * 256);
          selected = th < t1 ? i0 : th < t2 ? i1 : i2;
        } else {
          const gray = cr * 0.299 + cg * 0.587 + cb * 0.114;
          selected = gray > th ? 1 : 0;
        }
      } else {
        if (kernel) {
          red += rows[0][errorIndex];
          green += rows[0][errorIndex + 1];
          blue += rows[0][errorIndex + 2];
        } else if (kind === 'ordered') {
          const { matrix, size } = ORDERED[styleId]!;
          const cells = size * size;
          const threshold =
            ((matrix[(y % size) * size + (x % size)] + 0.5) / cells - 0.5) * BAYER_SPREAD;
          red += threshold;
          green += threshold;
          blue += threshold;
        }
        red = red < 0 ? 0 : red > 255 ? 255 : red;
        green = green < 0 ? 0 : green > 255 ? 255 : green;
        blue = blue < 0 ? 0 : blue > 255 ? 255 : blue;

        if (oklabLut) {
          const ir = Math.min(63, ((red + 0.5) | 0) >> 2);
          const ig = Math.min(63, ((green + 0.5) | 0) >> 2);
          const ib = Math.min(63, ((blue + 0.5) | 0) >> 2);
          selected = oklabLut[(ir << 12) | (ig << 6) | ib];
        } else {
          const gray = red * 0.299 + green * 0.587 + blue * 0.114;
          selected = gray >= 127.5 ? 1 : 0;
        }

        if (kernel) {
          const [pr, pg, pb] = palette[selected];
          let errRed = red - pr;
          let errGreen = green - pg;
          let errBlue = blue - pb;
          if (isColor) {
            const damp = styleId === 'atkinson' ? 1.0 : 0.85;
            errRed = Math.max(-maxColorErr, Math.min(maxColorErr, errRed * damp));
            errGreen = Math.max(-maxColorErr, Math.min(maxColorErr, errGreen * damp));
            errBlue = Math.max(-maxColorErr, Math.min(maxColorErr, errBlue * damp));
          }
          for (const [dx, dy, weight] of kernel) {
            const target = (x + (reverse ? -dx : dx) + 2) * 3;
            rows[dy][target] += errRed * weight;
            rows[dy][target + 1] += errGreen * weight;
            rows[dy][target + 2] += errBlue * weight;
          }
        }
      }

      const [pr, pg, pb] = palette[selected];
      preview[pixel] = pr;
      preview[pixel + 1] = pg;
      preview[pixel + 2] = pb;
      preview[pixel + 3] = 255;
      if (packing === '1bpp') {
        // Pigment 1 is white; GxEPD2 monochrome buffers use 1 = white.
        if (selected === 1) packed[linear >> 3] |= 0x80 >> (x & 7);
      } else if ((x & 1) === 0) {
        packed[linear >> 1] = selected << 4;
      } else {
        packed[linear >> 1] |= selected;
      }
    }
    const recycled = rows.shift()!;
    recycled.fill(0);
    rows.push(recycled);
    if (wantPacked && (y + 1) % progressStep === 0) {
      self.postMessage({ progress: Math.round(((y + 1) * 100) / height) });
    }
  }

  const post = self.postMessage as unknown as (message: unknown, transfer: Transferable[]) => void;
  if (wantPacked) post({ packed: packed.buffer, preview: preview.buffer }, [packed.buffer, preview.buffer]);
  else post({ preview: preview.buffer }, [preview.buffer]);
};
