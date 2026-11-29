"""Spectra 6 / monochrome palette, framing, dithering, and wire packing."""

from .dither import DITHER_PRESETS, DitherPreset, dither_image, render_preview
from .framing import (
    FrameGeometry,
    compose_diptych,
    compose_mat,
    estimate_focal_point,
    frame_geometry,
    frame_photos,
    smart_crop_image,
)
from .pack import (
    pack_frame,
    pack_r6pack,
    pack_raw_1bpp,
    pack_raw_4bpp,
    unpack_r6pack,
    unpack_raw_1bpp,
    unpack_raw_4bpp,
)
from .palette import Palette, load_palette, srgb_to_oklab
from .saliency import (
    compute_attention_map,
    estimate_smart_crop_center,
    find_optimal_crop_center,
)

__all__ = [
    "DITHER_PRESETS",
    "DitherPreset",
    "FrameGeometry",
    "Palette",
    "compose_diptych",
    "compose_mat",
    "compute_attention_map",
    "dither_image",
    "estimate_focal_point",
    "estimate_smart_crop_center",
    "find_optimal_crop_center",
    "frame_geometry",
    "frame_photos",
    "load_palette",
    "pack_frame",
    "pack_r6pack",
    "pack_raw_1bpp",
    "pack_raw_4bpp",
    "render_preview",
    "smart_crop_image",
    "srgb_to_oklab",
    "unpack_r6pack",
    "unpack_raw_1bpp",
    "unpack_raw_4bpp",
]
