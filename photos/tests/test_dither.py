"""Tests and performance benchmark for Spectra 6 Oklab serpentine dithering."""

from __future__ import annotations

import time

import numpy as np
import pytest
from PIL import Image

from reterm_photos.imaging import dither_image, load_palette, render_preview
from reterm_photos.imaging.dither import using_c_accelerator


def _gradient_image(width: int, height: int) -> Image.Image:
    x = np.linspace(0, 255, width, dtype=np.uint8)
    y = np.linspace(0, 255, height, dtype=np.uint8)
    xx, yy = np.meshgrid(x, y)
    r = xx
    g = yy
    b = ((xx.astype(np.uint16) + yy.astype(np.uint16)) // 2).astype(np.uint8)
    return Image.fromarray(np.stack([r, g, b], axis=-1), mode="RGB")


@pytest.mark.parametrize("preset", ["natural", "vivid", "film", "grain", "atkinson"])
def test_presets_produce_valid_indices(preset: str):
    palette = load_palette("e1004")
    img = _gradient_image(180, 240)
    indices = dither_image(img, palette, preset_name=preset)
    assert indices.shape == (240, 180)
    assert indices.dtype == np.uint8
    assert int(indices.min()) >= 0
    assert int(indices.max()) <= 5
    # Gradient should exercise multiple pigments (not collapse to black/white).
    assert len(np.unique(indices)) >= 5


def test_grain_preset_handles_monochrome_and_neutral_grays():
    e1001 = load_palette("e1001")
    e1004 = load_palette("e1004")
    gray = Image.new("RGB", (96, 96), (128, 128, 128))
    bw = dither_image(gray, e1001, preset_name="grain")
    assert set(np.unique(bw).tolist()) == {0, 1}
    # Mid-gray on E1004 should mix black and white cleanly without heavy color cast.
    c6 = dither_image(gray, e1004, preset_name="grain")
    counts = np.bincount(c6.ravel(), minlength=6) / c6.size
    assert counts[0] + counts[1] > 0.75


def test_c_accelerator_matches_python_fallback():
    if not using_c_accelerator():
        pytest.skip("C accelerator not available in this environment")
    palette = load_palette("e1004")
    img = _gradient_image(96, 72)
    for preset in ("natural", "atkinson"):
        idx_c = dither_image(img, palette, preset_name=preset, use_c=True)
        idx_py = dither_image(img, palette, preset_name=preset, use_c=False)
        np.testing.assert_array_equal(idx_c, idx_py)


def test_error_clamping_controls_out_of_gamut_runaway():
    palette = load_palette("e1004")
    # Solid saturated cyan/magenta block far from single Spectra 6 inks.
    slab = Image.new("RGB", (120, 120), (0, 220, 230))
    clamped = dither_image(slab, palette, preset_name="natural", error_clamp=0.25)
    assert int(clamped.min()) >= 0
    assert int(clamped.max()) <= 5
    # Clamped slab stays uniform across top and bottom halves (no error drift runaway).
    top_counts = np.bincount(clamped[:40].ravel(), minlength=6) / clamped[:40].size
    bot_counts = np.bincount(clamped[-40:].ravel(), minlength=6) / clamped[-40:].size
    assert float(np.max(np.abs(top_counts - bot_counts))) < 0.08


def test_working_and_measured_previews_differ():
    palette = load_palette("e1004")
    img = _gradient_image(120, 120)
    indices = dither_image(img, palette, preset_name="natural")
    working = render_preview(indices, palette, proof="working")
    measured = render_preview(indices, palette, proof="measured")
    assert working.size == (120, 120)
    assert measured.size == (120, 120)
    # Measured reflective black is elevated (~112,99,121) whereas working black is (0,0,0).
    assert np.asarray(measured).mean() > np.asarray(working).mean()


def test_full_1200x1600_dither_benchmark():
    palette = load_palette("e1004")
    img = _gradient_image(1200, 1600)
    # Warm up LUT cache once.
    dither_image(img.resize((60, 80)), palette, preset_name="natural")

    t0 = time.perf_counter()
    indices = dither_image(img, palette, preset_name="natural")
    elapsed = time.perf_counter() - t0

    assert indices.shape == (1600, 1200)
    print(f"\n[benchmark] 1200x1600 Oklab serpentine dither: {elapsed * 1000:.1f} ms (C={using_c_accelerator()})")
    assert elapsed < 1.0
