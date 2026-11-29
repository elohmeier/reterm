"""Wire packing and unpacking for reTerminal E1004 (raw 4bpp, r6pack) and E1001 (1bpp)."""

from __future__ import annotations

import hashlib

import numpy as np

from .framing import frame_geometry


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pack_raw_4bpp(indices: np.ndarray) -> tuple[bytes, str]:
    """Pack E1004 palette indices (0..5) into 4bpp (2 pixels/byte, high nibble first)."""
    arr = np.asarray(indices, dtype=np.uint8)
    if arr.ndim != 2 or (arr.shape[1] & 1) != 0:
        raise ValueError(f"4bpp packing requires 2D even-width array, got {arr.shape}")
    if arr.max(initial=0) > 15:
        raise ValueError("4bpp indices must be in 0..15")
    high = arr[:, 0::2] << 4
    low = arr[:, 1::2] & 0x0F
    packed = (high | low).tobytes()
    return packed, _sha256(packed)


def unpack_raw_4bpp(data: bytes, width: int, height: int) -> np.ndarray:
    expected = width * height // 2
    if len(data) != expected:
        raise ValueError(f"Expected {expected} bytes for {width}x{height} 4bpp, got {len(data)}")
    raw = np.frombuffer(data, dtype=np.uint8).reshape(height, width // 2)
    out = np.empty((height, width), dtype=np.uint8)
    out[:, 0::2] = (raw >> 4) & 0x0F
    out[:, 1::2] = raw & 0x0F
    return out


def pack_r6pack(indices: np.ndarray) -> tuple[bytes, str]:
    """Pack E1004 6-color indices (0..5) into lossless r6pack (3 pixels/byte: p0*36 + p1*6 + p2)."""
    arr = np.asarray(indices, dtype=np.uint8)
    if arr.ndim != 2 or (arr.shape[1] % 3) != 0:
        raise ValueError(f"r6pack requires 2D width divisible by 3, got {arr.shape}")
    if arr.max(initial=0) > 5:
        raise ValueError("r6pack indices must be in 0..5")
    p0 = arr[:, 0::3].astype(np.uint16)
    p1 = arr[:, 1::3].astype(np.uint16)
    p2 = arr[:, 2::3].astype(np.uint16)
    packed = (p0 * 36 + p1 * 6 + p2).astype(np.uint8).tobytes()
    return packed, _sha256(packed)


def unpack_r6pack(data: bytes, width: int, height: int) -> np.ndarray:
    if width % 3 != 0:
        raise ValueError(f"r6pack width must be divisible by 3, got {width}")
    expected = (width // 3) * height
    if len(data) != expected:
        raise ValueError(f"Expected {expected} bytes for {width}x{height} r6pack, got {len(data)}")
    raw = np.frombuffer(data, dtype=np.uint8).reshape(height, width // 3)
    out = np.empty((height, width), dtype=np.uint8)
    out[:, 0::3] = raw // 36
    rem = raw % 36
    out[:, 1::3] = rem // 6
    out[:, 2::3] = rem % 6
    return out


def pack_raw_1bpp(indices: np.ndarray) -> tuple[bytes, str]:
    """Pack E1001 monochrome indices (0=black, 1=white) into 1bpp (MSB left, bit set=white)."""
    arr = np.asarray(indices, dtype=np.uint8)
    if arr.ndim != 2 or (arr.shape[1] % 8) != 0:
        raise ValueError(f"1bpp packing requires 2D width divisible by 8, got {arr.shape}")
    bits = (arr == 1).astype(np.uint8)
    packed = np.packbits(bits, axis=1, bitorder="big").tobytes()
    return packed, _sha256(packed)


def unpack_raw_1bpp(data: bytes, width: int, height: int) -> np.ndarray:
    expected = width * height // 8
    if len(data) != expected:
        raise ValueError(f"Expected {expected} bytes for {width}x{height} 1bpp, got {len(data)}")
    raw = np.frombuffer(data, dtype=np.uint8).reshape(height, width // 8)
    return np.unpackbits(raw, axis=1, bitorder="big").astype(np.uint8)


def orient_for_panel(
    indices: np.ndarray, *, model: str = "e1004", orientation: str = "portrait"
) -> np.ndarray:
    """Rotate a landscape/portrait logical canvas to the hardware's native framebuffer geometry."""
    geom = frame_geometry(model, orientation)
    h, w = indices.shape
    if (w, h) == (geom.panel_width, geom.panel_height):
        return indices
    if (w, h) == (geom.canvas_width, geom.canvas_height) and geom.needs_panel_rotation:
        # Rotate 90 degrees CCW (matches PIL Image.ROTATE_90 used in tools/send-image.py).
        return np.ascontiguousarray(np.rot90(indices, k=1))
    raise ValueError(
        f"Indices shape {(w, h)} does not match {model}/{orientation} "
        f"(canvas={geom.canvas_size}, panel={(geom.panel_width, geom.panel_height)})"
    )


def pack_frame(
    indices: np.ndarray,
    *,
    model: str = "e1004",
    encoding: str = "raw",
    orientation: str = "portrait",
) -> tuple[bytes, str]:
    """Orient and pack an indexed frame into the device wire format."""
    panel_indices = orient_for_panel(indices, model=model, orientation=orientation)
    if model.lower() == "e1001":
        return pack_raw_1bpp(panel_indices)
    if encoding.lower() == "r6pack":
        return pack_r6pack(panel_indices)
    return pack_raw_4bpp(panel_indices)
