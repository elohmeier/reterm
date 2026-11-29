"""Orientation-aware gallery framing: auto_diptych, mat, and saliency smart_crop."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:
    pass


@dataclass(frozen=True)
class FrameGeometry:
    model: str
    orientation: str  # portrait | landscape
    canvas_width: int
    canvas_height: int
    panel_width: int
    panel_height: int

    @property
    def canvas_size(self) -> tuple[int, int]:
        return (self.canvas_width, self.canvas_height)

    @property
    def is_portrait(self) -> bool:
        return self.canvas_height > self.canvas_width

    @property
    def needs_panel_rotation(self) -> bool:
        return (self.canvas_width, self.canvas_height) != (
            self.panel_width,
            self.panel_height,
        )


def frame_geometry(model: str = "e1004", orientation: str = "portrait") -> FrameGeometry:
    m = model.lower()
    o = orientation.lower()
    if m == "e1001":
        panel_w, panel_h = 800, 480
        canvas_w, canvas_h = (480, 800) if o == "portrait" else (800, 480)
        return FrameGeometry("e1001", o, canvas_w, canvas_h, panel_w, panel_h)
    panel_w, panel_h = 1200, 1600
    canvas_w, canvas_h = (1600, 1200) if o == "landscape" else (1200, 1600)
    return FrameGeometry("e1004", o, canvas_w, canvas_h, panel_w, panel_h)


def open_photo(path: Path) -> Image.Image:
    """Open any supported photo (JPEG/PNG/HEIC/WebP), honoring EXIF orientation."""
    with Image.open(path) as img:
        return ImageOps.exif_transpose(img).convert("RGB")


def photo_matches_frame(
    photo_size: tuple[int, int], canvas_size: tuple[int, int]
) -> bool:
    """True when photo orientation matches the frame (or photo is near-square)."""
    pw, ph = photo_size
    if pw <= 0 or ph <= 0:
        return True
    ratio = pw / ph
    if 0.85 <= ratio <= 1.18:
        return True
    cw, ch = canvas_size
    return (ph >= pw) == (ch >= cw)


def estimate_focal_point(image: Image.Image) -> tuple[float, float]:
    """Fast deterministic saliency focal-point estimator in pure NumPy/Pillow.

    Combines Sobel edge energy, local color variance, and a warm skin-tone prior
    biased gently toward upper-center thirds (where faces usually live).
    Returns normalized (cx, cy) in [0.1, 0.9].
    """
    small = image.convert("RGB")
    small.thumbnail((160, 160), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    h, w, _ = arr.shape
    if h < 4 or w < 4:
        return (0.5, 0.45)

    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b

    # 1. Sobel gradient magnitude (edge energy).
    gx = (
        -luma[:-2, :-2]
        + luma[:-2, 2:]
        - 2.0 * luma[1:-1, :-2]
        + 2.0 * luma[1:-1, 2:]
        - luma[2:, :-2]
        + luma[2:, 2:]
    )
    gy = (
        -luma[:-2, :-2]
        - 2.0 * luma[:-2, 1:-1]
        - luma[:-2, 2:]
        + luma[2:, :-2]
        + 2.0 * luma[2:, 1:-1]
        + luma[2:, 2:]
    )
    edges = np.hypot(gx, gy)
    edges = edges / (float(edges.max()) + 1e-5)

    # 2. Local contrast / entropy proxy (3x3 luminance deviation).
    mean3 = (
        luma[:-2, :-2]
        + luma[:-2, 1:-1]
        + luma[:-2, 2:]
        + luma[1:-1, :-2]
        + luma[1:-1, 1:-1]
        + luma[1:-1, 2:]
        + luma[2:, :-2]
        + luma[2:, 1:-1]
        + luma[2:, 2:]
    ) / 9.0
    local_var = np.abs(luma[1:-1, 1:-1] - mean3)
    local_var = local_var / (float(local_var.max()) + 1e-5)

    # 3. Skin-tone warmth cluster in YCbCr (fast face/subject heuristic).
    cb = 128.0 - 0.168736 * r - 0.331264 * g + 0.5 * b
    cr = 128.0 + 0.5 * r - 0.418688 * g - 0.081312 * b
    skin = (
        (luma > 45.0)
        & (luma < 235.0)
        & (cb >= 77.0)
        & (cb <= 127.0)
        & (cr >= 133.0)
        & (cr <= 173.0)
    )[1:-1, 1:-1].astype(np.float32)

    # 4. Gentle center/upper-third prior so flat scenes default smoothly.
    yy, xx = np.mgrid[0 : h - 2, 0 : w - 2].astype(np.float32)
    nx = (xx + 1.0) / float(w)
    ny = (yy + 1.0) / float(h)
    prior = np.exp(-(((nx - 0.5) ** 2) / 0.18 + ((ny - 0.44) ** 2) / 0.18))

    saliency = (0.45 * edges + 0.30 * local_var + 0.65 * skin) * (0.4 + 0.6 * prior)
    # Emphasize peaks rather than flat background noise.
    saliency = np.maximum(saliency - float(np.percentile(saliency, 55)), 0.0) ** 1.5
    total = float(saliency.sum())
    if total <= 1e-6:
        return (0.5, 0.45)

    cx = float((saliency * nx).sum() / total)
    cy = float((saliency * ny).sum() / total)
    return (max(0.1, min(0.9, cx)), max(0.1, min(0.9, cy)))


def smart_crop_image(
    image: Image.Image,
    target_size: tuple[int, int],
    focal_point: tuple[float, float] | None = None,
) -> Image.Image:
    """Full-bleed cover crop centered around focal_point (or estimated saliency)."""
    tw, th = target_size
    rgb = image.convert("RGB")
    cx, cy = focal_point if focal_point is not None else estimate_focal_point(rgb)
    cx = max(0.0, min(1.0, cx))
    cy = max(0.0, min(1.0, cy))
    return ImageOps.fit(
        rgb,
        (tw, th),
        method=Image.Resampling.LANCZOS,
        centering=(cx, cy),
    )


def _load_caption_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _truncate_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int
) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    out = text
    while out and draw.textlength(out + "…", font=font) > max_width:
        out = out[:-1]
    return out.rstrip() + "…"


def _draw_footer(
    canvas: Image.Image,
    label: str,
    y_center: int,
    side_margin: int,
) -> None:
    text = label.strip()
    if not text:
        return
    draw = ImageDraw.Draw(canvas)
    font_size = max(14, round(min(canvas.size) * 0.02))
    font = _load_caption_font(font_size)
    max_w = canvas.width - 2 * side_margin
    fitted = _truncate_text(draw, text, font, max_w)
    bbox = draw.textbbox((0, 0), fitted, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = (canvas.width - tw) // 2
    y = y_center - th // 2
    draw.text((x, y), fitted, fill=(45, 45, 45), font=font)


def compose_mat(
    image: Image.Image,
    canvas_size: tuple[int, int],
    *,
    caption: str = "",
    show_captions: bool = True,
) -> Image.Image:
    """Single photo contained inside a clean museum passe-partout gallery mat."""
    cw, ch = canvas_size
    canvas = Image.new("RGB", (cw, ch), (255, 255, 255))

    margin = max(24, round(min(cw, ch) * 0.055))
    footer_extra = max(28, round(min(cw, ch) * 0.045)) if (show_captions and caption.strip()) else 0
    bottom_margin = margin + footer_extra

    inner_w = max(1, cw - 2 * margin)
    inner_h = max(1, ch - margin - bottom_margin)
    contained = ImageOps.contain(
        image.convert("RGB"), (inner_w, inner_h), method=Image.Resampling.LANCZOS
    )
    ox = margin + (inner_w - contained.width) // 2
    oy = margin + (inner_h - contained.height) // 2
    canvas.paste(contained, (ox, oy))

    # Subtle 1px hairline border around the print on white mat.
    draw = ImageDraw.Draw(canvas)
    draw.rectangle(
        [ox - 1, oy - 1, ox + contained.width, oy + contained.height],
        outline=(215, 215, 215),
        width=1,
    )

    if show_captions and caption.strip():
        footer_y = ch - bottom_margin // 2
        _draw_footer(canvas, caption, footer_y, margin)

    return canvas


def compose_diptych(
    img1: Image.Image,
    img2: Image.Image,
    canvas_size: tuple[int, int],
    *,
    focal_points: tuple[tuple[float, float] | None, tuple[float, float] | None] = (
        None,
        None,
    ),
    caption: str = "",
    show_captions: bool = True,
) -> Image.Image:
    """Compose two opposite-orientation photos as a 2-up gallery diptych."""
    cw, ch = canvas_size
    canvas = Image.new("RGB", (cw, ch), (255, 255, 255))

    margin = max(20, round(min(cw, ch) * 0.04))
    gap = max(16, round(min(cw, ch) * 0.028))
    has_footer = bool(show_captions and caption.strip())
    footer_h = max(36, round(min(cw, ch) * 0.05)) if has_footer else 0
    bottom_margin = margin + footer_h

    draw = ImageDraw.Draw(canvas)
    if ch >= cw:
        # Portrait frame: stack two landscape photos vertically.
        slot_w = cw - 2 * margin
        slot_h = (ch - margin - bottom_margin - gap) // 2
        boxes = [
            (margin, margin, slot_w, slot_h),
            (margin, margin + slot_h + gap, slot_w, slot_h),
        ]
    else:
        # Landscape frame: place two portrait photos side-by-side.
        slot_w = (cw - 2 * margin - gap) // 2
        slot_h = ch - margin - bottom_margin
        boxes = [
            (margin, margin, slot_w, slot_h),
            (margin + slot_w + gap, margin, slot_w, slot_h),
        ]

    for img, fp, (x, y, sw, sh) in zip((img1, img2), focal_points, boxes, strict=True):
        cropped = smart_crop_image(img, (sw, sh), focal_point=fp)
        canvas.paste(cropped, (x, y))
        draw.rectangle([x - 1, y - 1, x + sw, y + sh], outline=(215, 215, 215), width=1)

    if has_footer:
        footer_y = ch - bottom_margin // 2
        _draw_footer(canvas, caption, footer_y, margin)

    return canvas


def frame_photos(
    images: Sequence[Image.Image],
    *,
    mode: str = "auto_diptych",
    canvas_size: tuple[int, int] = (1200, 1600),
    focal_points: Sequence[tuple[float, float] | None] | None = None,
    caption: str = "",
    show_captions: bool = True,
) -> Image.Image:
    """Render 1 or 2 photos into a framed RGB canvas of exact canvas_size.

    Never rotates a photo 90 degrees sideways onto the frame.
    """
    if not images:
        raise ValueError("frame_photos requires at least one image")

    fps = list(focal_points) if focal_points is not None else [None] * len(images)
    while len(fps) < len(images):
        fps.append(None)

    mode_norm = mode.lower()
    if len(images) >= 2 and mode_norm == "auto_diptych":
        return compose_diptych(
            images[0],
            images[1],
            canvas_size,
            focal_points=(fps[0], fps[1]),
            caption=caption,
            show_captions=show_captions,
        )

    img = images[0]
    if mode_norm == "mat":
        return compose_mat(
            img, canvas_size, caption=caption, show_captions=show_captions
        )
    if mode_norm == "smart_crop":
        return smart_crop_image(img, canvas_size, focal_point=fps[0])

    # auto_diptych with a single photo: cover if orientation matches, mat if opposite.
    if photo_matches_frame(img.size, canvas_size):
        return smart_crop_image(img, canvas_size, focal_point=fps[0])
    return compose_mat(img, canvas_size, caption=caption, show_captions=show_captions)
