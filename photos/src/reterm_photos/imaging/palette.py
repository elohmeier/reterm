"""Measured E1004 Spectra 6 & E1001 palettes with linear black-point compensation and Oklab."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

BW_WORKING = ((0, 0, 0), (255, 255, 255))
BW_MEASURED = ((54, 56, 58), (242, 240, 234))


@dataclass(frozen=True)
class Palette:
    model: str
    names: tuple[str, ...]
    working_srgb: tuple[tuple[int, int, int], ...]
    measured_srgb: tuple[tuple[int, int, int], ...]
    working_oklab: np.ndarray  # shape (N, 3), float32

    @property
    def size(self) -> int:
        return len(self.working_srgb)

    def working_rgb_array(self) -> np.ndarray:
        return np.array(self.working_srgb, dtype=np.uint8)

    def measured_rgb_array(self) -> np.ndarray:
        return np.array(self.measured_srgb, dtype=np.uint8)


def _encode_srgb_channel(linear: float) -> int:
    linear = max(0.0, min(1.0, linear))
    encoded = (
        12.92 * linear
        if linear <= 0.0031308
        else 1.055 * (linear ** (1.0 / 2.4)) - 0.055
    )
    return round(encoded * 255)


def srgb_to_linear(srgb: np.ndarray) -> np.ndarray:
    """Convert sRGB in [0, 1] to linear-light RGB."""
    srgb = np.clip(srgb, 0.0, 1.0).astype(np.float32, copy=False)
    return np.where(
        srgb <= 0.04045,
        srgb / 12.92,
        ((srgb + 0.055) / 1.055) ** 2.4,
    ).astype(np.float32)


def srgb_to_oklab(rgb_u8: np.ndarray) -> np.ndarray:
    """Convert uint8 or float [0..255] RGB array (..., 3) to Oklab (..., 3) float32.

    Uses Björn Ottosson's exact D65 sRGB -> linear -> LMS -> Oklab transform.
    """
    arr = np.asarray(rgb_u8, dtype=np.float32)
    if arr.max(initial=0.0) > 1.0 or np.asarray(rgb_u8).dtype == np.uint8:
        arr = arr / 255.0
    lin = srgb_to_linear(arr)
    r = lin[..., 0]
    g = lin[..., 1]
    b = lin[..., 2]

    lms_l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    lms_m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    lms_s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = np.cbrt(np.maximum(lms_l, 0.0))
    m_ = np.cbrt(np.maximum(lms_m, 0.0))
    s_ = np.cbrt(np.maximum(lms_s, 0.0))

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_out = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return np.stack([L, a, b_out], axis=-1).astype(np.float32)


def resolve_profile_path(explicit: Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_path = os.environ.get("RETERM_PHOTOS_PROFILE_PATH")
    if env_path:
        candidates.append(Path(env_path))
    here = Path(__file__).resolve()
    candidates.extend(
        [
            Path("/app/profile.json"),
            here.parents[3] / "profiles" / "e1004-profile.json",
            here.parents[4] / "profiles" / "e1004-IMG_5327" / "profile.json",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"Could not find E1004 color profile (searched: {searched})")


def _load_e1004_profile(path: Path) -> Palette:
    profile = json.loads(path.read_text(encoding="utf-8"))
    entries = sorted(profile["palette"], key=lambda entry: entry["index"])
    if [entry["index"] for entry in entries] != list(range(6)):
        raise ValueError("color profile does not contain palette indices 0 through 5")

    measured_linear = [entry["measured"]["linear_srgb"] for entry in entries]
    black, white = measured_linear[0], measured_linear[1]
    scales = [white[ch] - black[ch] for ch in range(3)]
    if any(scale <= 0 for scale in scales):
        raise ValueError("color profile has invalid black/white endpoints")

    working_srgb = tuple(
        tuple(
            _encode_srgb_channel((color[ch] - black[ch]) / scales[ch])
            for ch in range(3)
        )
        for color in measured_linear
    )
    measured_srgb = tuple(
        tuple(int(v) for v in entry["measured"]["srgb8"]) for entry in entries
    )
    names = tuple(str(entry["name"]) for entry in entries)
    oklab = srgb_to_oklab(np.array(working_srgb, dtype=np.uint8))
    return Palette(
        model="e1004",
        names=names,
        working_srgb=working_srgb,
        measured_srgb=measured_srgb,
        working_oklab=oklab,
    )


@lru_cache(maxsize=8)
def load_palette(model: str = "e1004", profile_path: str | None = None) -> Palette:
    model_norm = model.lower()
    if model_norm == "e1001":
        oklab = srgb_to_oklab(np.array(BW_WORKING, dtype=np.uint8))
        return Palette(
            model="e1001",
            names=("black", "white"),
            working_srgb=BW_WORKING,
            measured_srgb=BW_MEASURED,
            working_oklab=oklab,
        )
    resolved = resolve_profile_path(Path(profile_path) if profile_path else None)
    return _load_e1004_profile(resolved)
