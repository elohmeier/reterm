"""Fast Spectra 6 Oklab serpentine & 3-ink blue-noise ditherer with C99 accelerator."""

from __future__ import annotations

import ctypes
import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance

from .palette import Palette, srgb_to_linear, srgb_to_oklab

log = logging.getLogger(__name__)

# 32x32 void-and-cluster (Ulichney) toroidal blue-noise threshold matrix
# (from Seeed E1004_SDcard_Slideshow/dither.cpp).
_BLUE_NOISE_32 = np.array(
    [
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
    ],
    dtype=np.uint8,
).reshape(32, 32)


@dataclass(frozen=True)
class DitherPreset:
    name: str
    gamma: float
    contrast: float
    saturation: float
    kernel: str  # floyd | atkinson | grain
    error_clamp: float = 0.85
    error_damping: float = 0.85
    scurve_strength: float = 0.0
    shadow_boost: float = 0.0
    highlight_compress: float = 1.0
    midpoint: float = 0.5


DITHER_PRESETS: dict[str, DitherPreset] = {
    "natural": DitherPreset(
        name="natural",
        gamma=1.08,
        contrast=1.05,
        saturation=1.12,
        kernel="floyd",
        error_clamp=0.85,
        error_damping=0.85,
    ),
    "vivid": DitherPreset(
        name="vivid",
        gamma=1.12,
        contrast=1.08,
        saturation=1.28,
        kernel="floyd",
        error_clamp=0.85,
        error_damping=0.88,
    ),
    "film": DitherPreset(
        name="film",
        gamma=1.0,
        contrast=1.0,
        saturation=1.18,
        kernel="floyd",
        error_clamp=0.85,
        error_damping=0.86,
        scurve_strength=0.72,
        shadow_boost=0.10,
        highlight_compress=1.45,
        midpoint=0.50,
    ),
    "grain": DitherPreset(
        name="grain",
        gamma=1.08,
        contrast=1.05,
        saturation=1.15,
        kernel="grain",
    ),
    "atkinson": DitherPreset(
        name="atkinson",
        gamma=1.06,
        contrast=1.04,
        saturation=1.10,
        kernel="atkinson",
        error_clamp=0.85,
        error_damping=1.0,
    ),
}


@lru_cache(maxsize=8)
def build_oklab_lut64(working_srgb: tuple[tuple[int, int, int], ...]) -> np.ndarray:
    """Precompute a 64x64x64 uint8 LUT mapping sRGB(r>>2, g>>2, b>>2) to nearest Oklab ink."""
    pal_u8 = np.array(working_srgb, dtype=np.uint8)
    pal_lab = srgb_to_oklab(pal_u8)  # (N, 3)

    # Represent each 6-bit bin by its center value in [0..255].
    levels = np.minimum(np.arange(64, dtype=np.float32) * 4.0 + 1.5, 255.0)
    rr, gg, bb = np.meshgrid(levels, levels, levels, indexing="ij")
    grid_rgb = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)
    grid_lab = srgb_to_oklab(grid_rgb)  # (262144, 3)

    # Perceptual Oklab squared Euclidean distance (L weighted slightly higher for e-ink crispness).
    diff = grid_lab[:, None, :] - pal_lab[None, :, :]
    weights = np.array([1.15, 1.0, 1.0], dtype=np.float32)
    dist2 = np.sum((diff * diff) * weights, axis=-1)
    lut = np.argmin(dist2, axis=-1).astype(np.uint8)
    return np.ascontiguousarray(lut)


def _linear_to_srgb_u8(lin: np.ndarray) -> np.ndarray:
    lin = np.clip(lin, 0.0, 1.0)
    enc = np.where(
        lin <= 0.0031308,
        12.92 * lin,
        1.055 * np.power(np.maximum(lin, 0.0031308), 1.0 / 2.4) - 0.055,
    )
    return np.clip(np.rint(enc * 255.0), 0, 255).astype(np.uint8)


def _closest_in_triangle_vec(
    a: np.ndarray, b: np.ndarray, c: np.ndarray, p: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized closest point on triangle (A, B, C) to P in linear RGB, as barycentric weights.

    Inputs have shape (..., 3); returns (wa, wb, wc) each of shape (...).
    """
    v0 = b - a
    v1 = c - a
    v2 = p - a

    d00 = np.sum(v0 * v0, axis=-1)
    d01 = np.sum(v0 * v1, axis=-1)
    d11 = np.sum(v1 * v1, axis=-1)
    d20 = np.sum(v2 * v0, axis=-1)
    d21 = np.sum(v2 * v1, axis=-1)
    denom = d00 * d11 - d01 * d01

    safe_denom = np.where(np.abs(denom) > 1e-8, denom, 1.0)
    v = (d11 * d20 - d01 * d21) / safe_denom
    w = (d00 * d21 - d01 * d20) / safe_denom
    u = 1.0 - v - w
    inside = (np.abs(denom) > 1e-8) & (u >= 0.0) & (v >= 0.0) & (w >= 0.0)

    # Project onto the three edges for points outside the triangle.
    best_d = np.full(p.shape[:-1], np.inf, dtype=np.float32)
    eu = np.ones(p.shape[:-1], dtype=np.float32)
    ev = np.zeros(p.shape[:-1], dtype=np.float32)
    ew = np.zeros(p.shape[:-1], dtype=np.float32)

    edges = ((a, b, 0, 1), (b, c, 1, 2), (c, a, 2, 0))
    for x0, x1, i0, i1 in edges:
        d = x1 - x0
        len2 = np.sum(d * d, axis=-1)
        safe_len2 = np.where(len2 > 1e-8, len2, 1.0)
        t = np.sum((p - x0) * d, axis=-1) / safe_len2
        t = np.where(len2 > 1e-8, np.clip(t, 0.0, 1.0), 0.0)
        m = x0 + d * t[..., None]
        dist2 = np.sum((m - p) ** 2, axis=-1)
        better = dist2 < best_d
        best_d = np.where(better, dist2, best_d)
        ws = [np.zeros_like(t), np.zeros_like(t), np.zeros_like(t)]
        ws[i0] = 1.0 - t
        ws[i1] = t
        eu = np.where(better, ws[0], eu)
        ev = np.where(better, ws[1], ev)
        ew = np.where(better, ws[2], ew)

    wa = np.where(inside, u, eu).astype(np.float32)
    wb = np.where(inside, v, ev).astype(np.float32)
    wc = np.where(inside, w, ew).astype(np.float32)
    return wa, wb, wc


@lru_cache(maxsize=8)
def build_triple_lut32(working_srgb: tuple[tuple[int, int, int], ...]) -> np.ndarray:
    """Precompute a 32x32x32x3 uint8 LUT of the best Oklab 3-ink triangle per 5-bit sRGB cell."""
    pal_u8 = np.array(working_srgb, dtype=np.uint8)
    pal_lin = srgb_to_linear(pal_u8.astype(np.float32) / 255.0)  # (N, 3)

    levels = np.linspace(0.0, 255.0, 32, dtype=np.float32)
    rr, gg, bb = np.meshgrid(levels, levels, levels, indexing="ij")
    grid_srgb = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)
    grid_lin = srgb_to_linear(grid_srgb / 255.0)  # (32768, 3)
    grid_lab = srgb_to_oklab(grid_srgb)  # (32768, 3)

    n = len(working_srgb)
    combos = list(combinations(range(n), 3))
    weights = np.array([1.15, 1.0, 1.0], dtype=np.float32)

    best_d = np.full(grid_lin.shape[0], np.inf, dtype=np.float32)
    best_tri = np.zeros((grid_lin.shape[0], 3), dtype=np.uint8)

    for ca, cb, cc in combos:
        wa, wb, wc = _closest_in_triangle_vec(
            pal_lin[ca], pal_lin[cb], pal_lin[cc], grid_lin
        )
        mix_lin = (
            wa[:, None] * pal_lin[ca]
            + wb[:, None] * pal_lin[cb]
            + wc[:, None] * pal_lin[cc]
        )
        # Convert linear mix to Oklab directly via srgb_to_oklab on linear->sRGB.
        mix_srgb = np.where(
            mix_lin <= 0.0031308,
            12.92 * mix_lin,
            1.055 * np.power(np.maximum(mix_lin, 0.0031308), 1.0 / 2.4) - 0.055,
        )
        mix_lab = srgb_to_oklab(np.clip(mix_srgb, 0.0, 1.0) * 255.0)
        diff = mix_lab - grid_lab
        d = np.sum((diff * diff) * weights, axis=-1)
        better = d < best_d
        best_d = np.where(better, d, best_d)
        best_tri[better] = (ca, cb, cc)

    return np.ascontiguousarray(best_tri)


def _dither_blue_noise_3ink(rgb: np.ndarray, palette: Palette) -> np.ndarray:
    """Vectorized Yliluoma-style 3-ink barycentric blue-noise dithering."""
    height, width, _ = rgb.shape
    bn = np.tile(_BLUE_NOISE_32, (height // 32 + 1, width // 32 + 1))[:height, :width]

    if palette.size <= 2:
        luma = (
            rgb[..., 0].astype(np.float32) * 0.299
            + rgb[..., 1].astype(np.float32) * 0.587
            + rgb[..., 2].astype(np.float32) * 0.114
        )
        return (luma > bn).astype(np.uint8)

    tri_lut = build_triple_lut32(palette.working_srgb)  # (32768, 3)
    pal_lin = srgb_to_linear(
        np.array(palette.working_srgb, dtype=np.float32) / 255.0
    )
    srgb_lin_lut = srgb_to_linear(np.arange(256, dtype=np.float32) / 255.0)

    r_idx = (rgb[..., 0] >> 3).astype(np.int32)
    g_idx = (rgb[..., 1] >> 3).astype(np.int32)
    b_idx = (rgb[..., 2] >> 3).astype(np.int32)
    cells = (r_idx << 10) | (g_idx << 5) | b_idx

    tri = tri_lut[cells]  # (H, W, 3)
    p_lin = srgb_lin_lut[rgb]  # (H, W, 3)

    wa, wb, wc = _closest_in_triangle_vec(
        pal_lin[tri[..., 0]],
        pal_lin[tri[..., 1]],
        pal_lin[tri[..., 2]],
        p_lin,
    )

    # Sort the 3 inks per pixel by descending weight so the dominant pigment
    # owns the low threshold band [0, t1).
    w_stack = np.stack([wa, wb, wc], axis=-1)
    order = np.argsort(-w_stack, axis=-1)
    w_sorted = np.take_along_axis(w_stack, order, axis=-1)
    i_sorted = np.take_along_axis(tri, order, axis=-1)

    t1 = np.clip(np.rint(w_sorted[..., 0] * 256.0), 0, 256).astype(np.int16)
    t2 = np.clip(
        np.rint((w_sorted[..., 0] + w_sorted[..., 1]) * 256.0), 0, 256
    ).astype(np.int16)
    th = bn.astype(np.int16)

    out = np.where(th < t1, i_sorted[..., 0], np.where(th < t2, i_sorted[..., 1], i_sorted[..., 2]))
    return np.ascontiguousarray(out.astype(np.uint8))


def _load_c_ditherer() -> ctypes.CDLL | None:
    here = Path(__file__).resolve().parent
    prebuilt = here / "_dither.so"
    so_path: Path | None = prebuilt if prebuilt.is_file() else None

    if so_path is None:
        src = here / "_dither.c"
        gcc = shutil.which("gcc") or shutil.which("cc")
        if src.is_file() and gcc:
            cache_dir = Path(tempfile.gettempdir()) / "reterm-photos-accel"
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                target = cache_dir / "_dither.so"
                if (
                    not target.is_file()
                    or target.stat().st_mtime < src.stat().st_mtime
                ):
                    subprocess.run(
                        [
                            gcc,
                            "-O3",
                            "-shared",
                            "-fPIC",
                            "-std=c99",
                            str(src),
                            "-o",
                            str(target),
                            "-lm",
                        ],
                        check=True,
                        capture_output=True,
                    )
                so_path = target
            except Exception as exc:
                log.warning("Could not compile _dither.c accelerator: %s", exc)
                return None

    if so_path is None:
        return None

    try:
        lib = ctypes.CDLL(str(so_path))
        lib.dither_serpentine.argtypes = [
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
            ctypes.c_float,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_uint8),
        ]
        lib.dither_serpentine.restype = ctypes.c_int
        return lib
    except OSError as exc:
        log.warning("Failed to load _dither.so: %s", exc)
        return None


_C_LIB = _load_c_ditherer()


def using_c_accelerator() -> bool:
    return _C_LIB is not None


def _apply_luminance_scurve(
    rgb: Image.Image,
    *,
    strength: float,
    shadow_boost: float,
    highlight_compress: float,
    midpoint: float,
) -> Image.Image:
    """Luminance-preserving filmic S-curve for e-paper's narrow dynamic range.

    Operates on perceptual sRGB luminance (lifting deep shadows and rolling off
    bright highlights to prevent clipping to flat white/black) and scales linear
    RGB proportionally to preserve chromaticity, with soft highlight roll-off.
    """
    arr = np.asarray(rgb, dtype=np.float32) / 255.0
    lin = srgb_to_linear(arr)
    y = (
        0.2126729 * lin[..., 0]
        + 0.7151522 * lin[..., 1]
        + 0.0721750 * lin[..., 2]
    )
    # Work in perceptual lightness l = y^(1/2.2) so midpoint=0.5 sits in midtones.
    l_in = np.power(np.clip(y, 0.0, 1.0), 1.0 / 2.2)

    # Piecewise smooth S-curve: shadow toe lift + highlight shoulder compression.
    k = max(0.0, min(1.0, strength))
    mid = max(0.1, min(0.9, midpoint))
    hi_pow = max(0.5, highlight_compress)
    sh_pow = max(0.35, 1.0 - shadow_boost * 1.5)

    below = l_in <= mid
    t_lo = np.clip(l_in / mid, 0.0, 1.0)
    t_hi = np.clip((l_in - mid) / (1.0 - mid), 0.0, 1.0)
    # Shadow lift bends upward; highlight compression rolls off softly near 1.0.
    curve_lo = mid * np.power(t_lo, sh_pow)
    curve_hi = mid + (1.0 - mid) * (1.0 - np.power(1.0 - t_hi, 1.0 / hi_pow))
    l_curved = np.where(below, curve_lo, curve_hi)

    l_out = (1.0 - k) * l_in + k * l_curved
    y_out = np.power(np.clip(l_out, 0.0, 1.0), 2.2)

    # Preserve chromaticity by scaling linear RGB by y_out / y; softly pull
    # out-of-range highlights toward neutral luminance so hues never clip harsh.
    scale = np.where(y > 1e-6, y_out / np.maximum(y, 1e-6), 0.0)
    scaled = lin * scale[..., None]
    peak = np.max(scaled, axis=-1, keepdims=True)
    overflow = peak > 1.0
    if np.any(overflow):
        # Blend overflowing pixels toward neutral y_out just enough to stay <= 1.0.
        y3 = y_out[..., None]
        denom = np.maximum(peak - y3, 1e-6)
        alpha = np.clip((1.0 - y3) / denom, 0.0, 1.0)
        scaled = np.where(overflow, y3 + alpha * (scaled - y3), scaled)

    return Image.fromarray(_linear_to_srgb_u8(scaled), mode="RGB")


def apply_tone_prep(image: Image.Image, preset: DitherPreset) -> Image.Image:
    """Apply tone prep (optional luminance S-curve, shadow-lift gamma, contrast, saturation)."""
    rgb = image.convert("RGB")
    if preset.scurve_strength > 0.0:
        rgb = _apply_luminance_scurve(
            rgb,
            strength=preset.scurve_strength,
            shadow_boost=preset.shadow_boost,
            highlight_compress=preset.highlight_compress,
            midpoint=preset.midpoint,
        )
    if preset.gamma != 1.0:
        inv = 1.0 / preset.gamma
        lut = [round(255.0 * ((v / 255.0) ** inv)) for v in range(256)]
        rgb = rgb.point(lut * 3)
    if preset.contrast != 1.0:
        rgb = ImageEnhance.Contrast(rgb).enhance(preset.contrast)
    if preset.saturation != 1.0:
        rgb = ImageEnhance.Color(rgb).enhance(preset.saturation)
    return rgb


def _dither_python_fallback(
    rgb: np.ndarray,
    lut64: np.ndarray,
    palette_rgb: np.ndarray,
    kernel_id: int,
    error_clamp: float,
    error_damping: float,
) -> np.ndarray:
    """Pure-Python fallback when C accelerator is unavailable."""
    height, width, _ = rgb.shape
    out = np.empty((height, width), dtype=np.uint8)
    row0 = np.zeros((width + 4, 3), dtype=np.float32)
    row1 = np.zeros((width + 4, 3), dtype=np.float32)
    row2 = np.zeros((width + 4, 3), dtype=np.float32)
    max_err = max(0.0, min(1.0, error_clamp)) * 255.0
    damp = max(0.0, min(1.0, error_damping))

    for y in range(height):
        reverse = (y & 1) == 1
        direction = -1 if reverse else 1
        xs = range(width - 1, -1, -1) if reverse else range(width)
        row_rgb = rgb[y]
        out_row = out[y]
        for x in xs:
            px = row_rgb[x].astype(np.float32) + row0[x + 2]
            cr = 0.0 if px[0] < 0.0 else (255.0 if px[0] > 255.0 else float(px[0]))
            cg = 0.0 if px[1] < 0.0 else (255.0 if px[1] > 255.0 else float(px[1]))
            cb = 0.0 if px[2] < 0.0 else (255.0 if px[2] > 255.0 else float(px[2]))

            ir = min(63, int(cr + 0.5) >> 2)
            ig = min(63, int(cg + 0.5) >> 2)
            ib = min(63, int(cb + 0.5) >> 2)
            sel = int(lut64[(ir << 12) | (ig << 6) | ib])
            out_row[x] = sel

            pr, pg, pb = palette_rgb[sel]
            er = max(-max_err, min(max_err, (cr - pr) * damp))
            eg = max(-max_err, min(max_err, (cg - pg) * damp))
            eb = max(-max_err, min(max_err, (cb - pb) * damp))

            if kernel_id == 1:
                w = 0.125
                for dx, rbuf in (
                    (direction, row0),
                    (2 * direction, row0),
                    (-direction, row1),
                    (0, row1),
                    (direction, row1),
                    (0, row2),
                ):
                    rbuf[x + dx + 2, 0] += er * w
                    rbuf[x + dx + 2, 1] += eg * w
                    rbuf[x + dx + 2, 2] += eb * w
            else:
                row0[x + direction + 2, 0] += er * (7.0 / 16.0)
                row0[x + direction + 2, 1] += eg * (7.0 / 16.0)
                row0[x + direction + 2, 2] += eb * (7.0 / 16.0)
                row1[x - direction + 2, 0] += er * (3.0 / 16.0)
                row1[x - direction + 2, 1] += eg * (3.0 / 16.0)
                row1[x - direction + 2, 2] += eb * (3.0 / 16.0)
                row1[x + 2, 0] += er * (5.0 / 16.0)
                row1[x + 2, 1] += eg * (5.0 / 16.0)
                row1[x + 2, 2] += eb * (5.0 / 16.0)
                row1[x + direction + 2, 0] += er * (1.0 / 16.0)
                row1[x + direction + 2, 1] += eg * (1.0 / 16.0)
                row1[x + direction + 2, 2] += eb * (1.0 / 16.0)
        row0, row1, row2 = row1, row2, row0
        row2.fill(0.0)
    return out


def dither_image(
    image: Image.Image,
    palette: Palette,
    preset_name: str = "natural",
    *,
    error_clamp: float | None = None,
    use_c: bool = True,
) -> np.ndarray:
    """Dither an RGB PIL image into palette indices (height, width) uint8."""
    preset = DITHER_PRESETS.get(preset_name, DITHER_PRESETS["natural"])
    prepped = apply_tone_prep(image, preset)
    rgb = np.ascontiguousarray(np.asarray(prepped, dtype=np.uint8))

    if preset.kernel == "grain":
        return _dither_blue_noise_3ink(rgb, palette)

    height, width, _ = rgb.shape

    lut64 = build_oklab_lut64(palette.working_srgb)
    pal_f32 = np.ascontiguousarray(np.array(palette.working_srgb, dtype=np.float32))
    kernel_id = 1 if preset.kernel == "atkinson" else 0
    clamp_val = preset.error_clamp if error_clamp is None else error_clamp
    damp_val = preset.error_damping

    if use_c and _C_LIB is not None:
        out = np.empty((height, width), dtype=np.uint8)
        rc = _C_LIB.dither_serpentine(
            rgb.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            width,
            height,
            lut64.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            pal_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            kernel_id,
            ctypes.c_float(clamp_val),
            ctypes.c_float(damp_val),
            out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        )
        if rc == 0:
            return out
        log.warning("C ditherer returned %s; falling back to Python", rc)

    return _dither_python_fallback(
        rgb, lut64, pal_f32, kernel_id, clamp_val, damp_val
    )


def render_preview(
    indices: np.ndarray, palette: Palette, *, proof: str = "working"
) -> Image.Image:
    """Render palette index array (H, W) into an RGB PIL preview image.

    proof="working": vibrant working sRGB colors.
    proof="measured": realistic reflective E1004 paper appearance from profile.json.
    """
    table = (
        palette.measured_rgb_array()
        if proof == "measured"
        else palette.working_rgb_array()
    )
    rgb = table[indices]
    return Image.fromarray(rgb, mode="RGB")
