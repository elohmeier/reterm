"""Tests for orientation-aware framing: auto_diptych, mat, smart_crop, saliency."""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from reterm_photos.db import PhotoRecord
from reterm_photos.imaging import (
    estimate_focal_point,
    find_optimal_crop_center,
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


def test_default_framing_is_single_image_smart_crop():
    records = [
        PhotoRecord(guid="l1", source="local", local_path="/tmp/l1.jpg", width=1600, height=1000),
        PhotoRecord(guid="l2", source="local", local_path="/tmp/l2.jpg", width=1600, height=1000),
    ]
    slots = build_slots(records, model="e1004", orientation="portrait")
    assert len(slots) == 2
    assert all(s.kind == "single" for s in slots)


def test_sliding_window_picks_stronger_subject_instead_of_empty_gap():
    # Two separated subjects on a wide 4:3 attention map (cropped to 3:4 portrait):
    # a strong subject at x ~ 0.22 and a weaker one at x ~ 0.85.
    # Naive center-of-mass would land near ~0.48 (empty gap); sliding window must lock onto ~0.28.
    attn = np.zeros((160, 160), dtype=np.float32)
    attn[40:120, 20:50] = 1.0  # strong subject on left
    attn[50:110, 130:145] = 0.6  # weaker subject on far right

    fx, fy = find_optimal_crop_center(attn, (1600, 1200), (1200, 1600))
    assert fx < 0.40, f"Expected window locked on left subject, got fx={fx:.3f}"
    assert fy == 0.5


def test_sliding_window_avoids_slicing_subject_on_border():
    # Subject centered cleanly at x ~ 0.30 on a 4:3 map (window width = 0.5625 * 160 = 90 px).
    attn = np.zeros((160, 160), dtype=np.float32)
    attn[30:130, 36:60] = 1.0
    fx, _ = find_optimal_crop_center(attn, (1600, 1200), (1200, 1600))
    # Window spans [fx - 0.28125, fx + 0.28125]; subject [0.225, 0.375] must sit well inside.
    win_half = 0.5 * (1200 / 1600) / (1600 / 1200)
    assert fx - win_half < 0.20
    assert fx + win_half > 0.40
