"""Tests for E1004/E1001 palettes and wire packing (raw 4bpp, r6pack, 1bpp)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

from reterm_photos.imaging import (
    load_palette,
    pack_frame,
    pack_r6pack,
    pack_raw_1bpp,
    pack_raw_4bpp,
    unpack_r6pack,
    unpack_raw_1bpp,
    unpack_raw_4bpp,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_PROFILE = Path(__file__).resolve().parents[1] / "profiles" / "e1004-profile.json"
CANONICAL_PROFILE = REPO_ROOT / "profiles" / "e1004-IMG_5327" / "profile.json"
CHECK_SYNC_SCRIPT = REPO_ROOT / "tools" / "check-palette-sync.py"


def test_bundled_profile_matches_canonical_and_check_sync():
    assert BUNDLED_PROFILE.is_file()
    bundled = load_palette("e1004", str(BUNDLED_PROFILE))
    assert bundled.size == 6
    assert bundled.names == ("black", "white", "green", "blue", "red", "yellow")
    assert bundled.working_srgb[0] == (0, 0, 0)
    assert bundled.working_srgb[1] == (255, 255, 255)
    assert bundled.working_oklab.shape == (6, 3)

    if CANONICAL_PROFILE.is_file():
        canonical = load_palette("e1004", str(CANONICAL_PROFILE))
        assert bundled.working_srgb == canonical.working_srgb
        assert bundled.measured_srgb == canonical.measured_srgb
        np.testing.assert_allclose(bundled.working_oklab, canonical.working_oklab, atol=1e-6)

        # Cross-check exact equivalence with tools/check-palette-sync.py
        spec = importlib.util.spec_from_file_location("check_palette_sync", CHECK_SYNC_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        assert list(bundled.working_srgb) == mod.profile_colors(CANONICAL_PROFILE)


def test_e1001_palette():
    pal = load_palette("e1001")
    assert pal.size == 2
    assert pal.working_srgb == ((0, 0, 0), (255, 255, 255))
    assert pal.measured_srgb != pal.working_srgb


def test_raw_4bpp_roundtrip_and_exact_e1004_length():
    rng = np.random.default_rng(42)
    indices = rng.integers(0, 6, size=(1600, 1200), dtype=np.uint8)
    packed, sha = pack_raw_4bpp(indices)
    assert len(packed) == 960_000
    assert len(sha) == 64

    # High nibble = even pixel, low nibble = odd pixel.
    assert packed[0] == ((int(indices[0, 0]) << 4) | int(indices[0, 1]))
    unpacked = unpack_raw_4bpp(packed, 1200, 1600)
    np.testing.assert_array_equal(unpacked, indices)


def test_r6pack_roundtrip_all_216_triplets_and_exact_e1004_length():
    # Exhaustively test all 6^3 = 216 combinations.
    triplets = np.array(
        [[a, b, c] for a in range(6) for b in range(6) for c in range(6)],
        dtype=np.uint8,
    )
    packed_t, _ = pack_r6pack(triplets)
    assert list(packed_t) == list(range(216))
    np.testing.assert_array_equal(unpack_r6pack(packed_t, 3, 216), triplets)

    # Full E1004 portrait frame: 400 bytes/row * 1600 = 640,000 bytes.
    rng = np.random.default_rng(99)
    indices = rng.integers(0, 6, size=(1600, 1200), dtype=np.uint8)
    packed, sha = pack_r6pack(indices)
    assert len(packed) == 640_000
    assert len(sha) == 64
    unpacked = unpack_r6pack(packed, 1200, 1600)
    np.testing.assert_array_equal(unpacked, indices)


def test_r6pack_rejects_out_of_range_indices():
    bad = np.array([[0, 6, 1]], dtype=np.uint8)
    with pytest.raises(ValueError):
        pack_r6pack(bad)


def test_e1001_1bpp_roundtrip_and_length():
    rng = np.random.default_rng(7)
    indices = rng.integers(0, 2, size=(480, 800), dtype=np.uint8)
    packed, sha = pack_raw_1bpp(indices)
    assert len(packed) == 48_000
    assert len(sha) == 64
    unpacked = unpack_raw_1bpp(packed, 800, 480)
    np.testing.assert_array_equal(unpacked, indices)


def test_pack_frame_landscape_rotates_to_physical_e1004_geometry():
    # Landscape logical canvas is 1600x1200 -> array shape (1200, 1600).
    logical = np.zeros((1200, 1600), dtype=np.uint8)
    logical[:, :800] = 4  # red left half
    logical[:, 800:] = 3  # blue right half

    packed_raw, _ = pack_frame(logical, model="e1004", encoding="raw", orientation="landscape")
    packed_r6, _ = pack_frame(logical, model="e1004", encoding="r6pack", orientation="landscape")
    assert len(packed_raw) == 960_000
    assert len(packed_r6) == 640_000

    # Both encodings unpack to the exact same physical 1200x1600 panel buffer.
    np.testing.assert_array_equal(
        unpack_raw_4bpp(packed_raw, 1200, 1600),
        unpack_r6pack(packed_r6, 1200, 1600),
    )
