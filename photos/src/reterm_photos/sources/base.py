"""PhotoSource protocol, SyncResult, and EXIF metadata helper."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from PIL import ExifTags, Image, ImageOps

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:
    pass

_EXIF_TAGS = {v: k for k, v in ExifTags.TAGS.items()}


@dataclass
class SyncResult:
    source: str
    ok: bool = True
    total: int = 0
    added: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    stream_name: str = ""
    error: str = ""


class PhotoSource(Protocol):
    name: str

    def sync(self) -> SyncResult: ...


def _normalize_exif_date(raw: str) -> str:
    """Convert EXIF 'YYYY:MM:DD HH:MM:SS' into ISO-like 'YYYY-MM-DDTHH:MM:SS'."""
    text = raw.strip().replace("\x00", "")
    if len(text) >= 10 and text[4] == ":" and text[7] == ":":
        date_part = f"{text[0:4]}-{text[5:7]}-{text[8:10]}"
        rest = text[10:].strip()
        return f"{date_part}T{rest}" if rest else date_part
    return text


def extract_image_metadata(path: Path) -> dict[str, object]:
    """Read transposed dimensions, EXIF date, and optional EXIF description."""
    width = 0
    height = 0
    exif_date = ""
    description = ""

    with Image.open(path) as opened:
        exif = opened.getexif()
        if exif:
            for tag_name in ("DateTimeOriginal", "DateTimeDigitized", "DateTime"):
                tag_id = _EXIF_TAGS.get(tag_name)
                if tag_id and tag_id in exif:
                    val = exif.get(tag_id)
                    if isinstance(val, str) and val.strip():
                        exif_date = _normalize_exif_date(val)
                        break
            if not exif_date:
                # Check ExifIFD sub-IFD (0x8769) where DateTimeOriginal often resides.
                try:
                    sub = exif.get_ifd(0x8769)
                    for tag_name in ("DateTimeOriginal", "DateTimeDigitized"):
                        tag_id = _EXIF_TAGS.get(tag_name)
                        if tag_id and tag_id in sub:
                            val = sub.get(tag_id)
                            if isinstance(val, str) and val.strip():
                                exif_date = _normalize_exif_date(val)
                                break
                except Exception:
                    pass
            desc_id = _EXIF_TAGS.get("ImageDescription")
            if desc_id and desc_id in exif:
                val = exif.get(desc_id)
                if isinstance(val, str):
                    description = val.strip()

        transposed = ImageOps.exif_transpose(opened)
        width, height = transposed.size

    return {
        "width": width,
        "height": height,
        "exif_date": exif_date,
        "description": description,
    }
