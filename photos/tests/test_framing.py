"""Tests for orientation-aware framing: auto_diptych, mat, smart_crop, saliency."""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from reterm_photos.db import PhotoRecord
from reterm_photos.imaging import (
    estimate_focal_point,
    frame_geometry,
    frame_photos,
    smart_crop_image,
)
from reterm_photos.scheduler import build_slots


def test_frame_geometries():
    assert frame_geometry("e1004", "portrait").canvas_size == (1200, 1600)
    assert not frame_geometry("e1004", "portrait").needs_panel_rotation
    assert frame_geometry("e1004", "landscape").canvas_size == (1600, 1200)
    assert frame_geometry("e1004", "landscape").needs_panel_rotation
    assert frame_geometry("e1001", "landscape").canvas_size == (800, 480)
    assert not frame_geometry("e1001", "landscape").needs_panel_rotation


def test_auto_diptych_pairs_two_landscapes_and_falls_back_odd_to_mat():
    records = [
        PhotoRecord(guid="p1", source="local", local_path="/tmp/p1.jpg", width=1200, height=1600),
        PhotoRecord(guid="l1", source="local", local_path="/tmp/l1.jpg", width=1600, height=1000),
        PhotoRecord(guid="l2", source="local", local_path="/tmp/l2.jpg", width=1600, height=1000),
        PhotoRecord(guid="l3", source="local", local_path="/tmp/l3.jpg", width=1600, height=1000),
    ]
    slots = build_slots(records, model="e1004", orientation="portrait", framing_mode="auto_diptych")
    diptychs = [s for s in slots if s.kind == "diptych"]
    singles = [s for s in slots if s.kind == "single"]
    assert len(diptychs) == 1
    assert len(diptychs[0].photo_guids) == 2
    assert len(singles) == 2  # p1 (cover) + odd l3 (mat)

    # Render diptych on portrait canvas: top red, bottom blue, white outer border & center divider.
    top = Image.new("RGB", (800, 500), (200, 40, 40))
    bot = Image.new("RGB", (800, 500), (40, 70, 200))
    canvas = frame_photos([top, bot], mode="auto_diptych", canvas_size=(600, 800), caption="Summer")
    assert canvas.size == (600, 800)
    arr = np.asarray(canvas)
    # Outer top-left margin is crisp white.
    assert tuple(arr[4, 4]) == (255, 255, 255)
    # Top slot center is red, bottom slot center is blue.
    assert arr[180, 300, 0] > 180 and arr[180, 300, 2] < 60
    assert arr[560, 300, 2] > 180 and arr[560, 300, 0] < 60

    # Odd single landscape on portrait canvas falls back to mat (white top/bottom borders, never rotated sideways!).
    mat_canvas = frame_photos([top], mode="auto_diptych", canvas_size=(600, 800), caption="Solo")
    marr = np.asarray(mat_canvas)
    assert tuple(marr[10, 300]) == (255, 255, 255)
    assert marr[380, 300, 0] > 180


def test_never_rotates_landscape_photo_sideways():
    # Horizontal gradient (left=black, right=red) on a landscape photo.
    img = Image.new("RGB", (800, 400), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([400, 0, 799, 399], fill=(220, 30, 30))

    # On a portrait frame in mat mode, left stays black and right stays red (never rotated 90 deg!).
    framed = frame_photos([img], mode="mat", canvas_size=(600, 800), show_captions=False)
    arr = np.asarray(framed)
    left_sample = arr[400, 150]
    right_sample = arr[400, 450]
    assert left_sample[0] < 30
    assert right_sample[0] > 190


def test_saliency_and_manual_focal_point_smart_crop():
    # Wide landscape photo with a distinct warm-skin + high-contrast subject on the far right.
    img = Image.new("RGB", (900, 300), (225, 230, 235))
    draw = ImageDraw.Draw(img)
    # Draw face-like warm circle + dark contrast features on far right (x ~ 740).
    draw.ellipse([690, 70, 810, 190], fill=(215, 165, 130), outline=(40, 30, 25), width=4)
    draw.ellipse([725, 110, 740, 125], fill=(30, 25, 20))
    draw.ellipse([760, 110, 775, 125], fill=(30, 25, 20))

    cx, _cy = estimate_focal_point(img)
    assert cx > 0.65, f"Expected saliency cx on right half, got {cx:.3f}"

    # Manual override to far left should show uniform pale background instead of the right subject.
    left_crop = smart_crop_image(img, (300, 300), focal_point=(0.05, 0.5))
    right_crop = smart_crop_image(img, (300, 300), focal_point=(0.95, 0.5))
    assert np.asarray(left_crop).std() < 5.0
    assert np.asarray(right_crop).std() > 20.0
