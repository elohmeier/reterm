"""Shared pytest fixtures for reterm-photos tests."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image


def make_jpeg_bytes(
    width: int,
    height: int,
    color: tuple[int, int, int] = (120, 160, 200),
    *,
    exif_date: str | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    exif = img.getexif()
    if exif_date:
        # 306 = DateTime, 36867 = DateTimeOriginal
        exif[306] = exif_date
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90, exif=exif.tobytes() if exif_date else b"")
    return buf.getvalue()


@pytest.fixture
def sample_photos_dir(tmp_path: Path) -> Path:
    d = tmp_path / "album"
    d.mkdir()
    specs = [
        ("portrait_1.jpg", 600, 800, (190, 90, 70), "2026:07:10 10:00:00"),
        ("portrait_2.jpg", 600, 800, (70, 140, 190), "2026:07:11 11:00:00"),
        ("landscape_1.jpg", 800, 500, (90, 170, 90), "2026:07:12 12:00:00"),
        ("landscape_2.jpg", 800, 500, (210, 180, 60), "2026:07:13 13:00:00"),
        ("portrait_3.jpg", 600, 800, (140, 100, 170), "2026:07:14 14:00:00"),
        ("portrait_4.jpg", 600, 800, (200, 130, 110), "2026:07:15 15:00:00"),
    ]
    for name, w, h, rgb, dt in specs:
        (d / name).write_bytes(make_jpeg_bytes(w, h, rgb, exif_date=dt))
    return d
