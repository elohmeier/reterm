"""Fast Spectra 6 Oklab serpentine ditherer with C99 accelerator and pure-Python fallback."""

from __future__ import annotations

import ctypes
import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance

from .palette import Palette, srgb_to_oklab

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DitherPreset:
    name: str
    gamma: float
    contrast: float
    saturation: float
    kernel: str  # floyd | atkinson
    error_clamp: float = 0.85
    error_damping: float = 0.85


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


def apply_tone_prep(image: Image.Image, preset: DitherPreset) -> Image.Image:
    """Apply subtle shadow-lift gamma, contrast, and saturation prep for e-paper."""
    rgb = image.convert("RGB")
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
