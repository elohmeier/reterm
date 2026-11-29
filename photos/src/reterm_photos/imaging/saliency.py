"""Neural attention & face-aware optimal crop placement (U2-Net-P + YuNet ONNX).

Uses two tiny, permissively licensed ONNX models when available:
- ``u2netp.onnx`` (4.4 MB, Apache 2.0): general salient-object heatmap for any
  subject (people, trains, landmarks, pets, food, architecture).
- ``face_detection_yunet_2023mar.onnx`` (227 KB, MIT): boosts human faces and
  adds forehead headroom so portraits/group photos never clip heads.

On top of the 320x320 attention map, an exact O(N) sliding-window prefix-sum
search finds the target-aspect crop window that maximizes contained attention
while penalizing high-attention pixels sliced across the crop borders.

Falls back gracefully to a fast NumPy saliency heatmap if ``onnxruntime`` or
the model files are unavailable.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

log = logging.getLogger(__name__)

U2NETP_FILENAME = "u2netp.onnx"
YUNET_FILENAME = "face_detection_yunet_2023mar.onnx"

_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

_SESSION_LOCK = threading.Lock()
_SESSIONS: dict[str, Any] = {}


def _find_model_file(filename: str, models_dir: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if models_dir is not None:
        candidates.append(models_dir / filename)
    env_dir = os.environ.get("RETERM_PHOTOS_MODELS_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir) / filename)
    candidates.extend(
        [
            Path("/app/models") / filename,
            Path.home() / ".cache" / "reterm-photos" / "models" / filename,
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def _get_ort_session(model_path: Path) -> Any | None:
    key = str(model_path.resolve())
    with _SESSION_LOCK:
        if key in _SESSIONS:
            return _SESSIONS[key]
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(4, max(1, os.cpu_count() or 1))
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = ort.InferenceSession(
                key, sess_options=opts, providers=["CPUExecutionProvider"]
            )
            _SESSIONS[key] = sess
            log.info("Loaded ONNX attention model %s", model_path.name)
            return sess
        except Exception as exc:
            log.warning("Could not load ONNX model %s: %s", model_path, exc)
            _SESSIONS[key] = None
            return None


def _run_u2netp(image: Image.Image, sess: Any) -> np.ndarray:
    """Run U2-Net-P at 320x320 and return a float32 [320, 320] heatmap in [0, 1]."""
    resized = image.convert("RGB").resize((320, 320), Image.Resampling.BILINEAR)
    arr = np.asarray(resized, dtype=np.float32) / 255.0
    arr = (arr - _IMAGENET_MEAN) / _IMAGENET_STD
    blob = np.ascontiguousarray(arr.transpose(2, 0, 1)[np.newaxis, ...])

    input_name = sess.get_inputs()[0].name
    output_name = sess.get_outputs()[0].name
    out = sess.run([output_name], {input_name: blob})[0]
    sal = np.squeeze(out).astype(np.float32)

    lo = float(sal.min())
    hi = float(sal.max())
    if hi - lo < 0.05:
        return np.full((320, 320), 0.1, dtype=np.float32)
    return (sal - lo) / (hi - lo)


def _nms_boxes(
    boxes: np.ndarray, scores: np.ndarray, iou_threshold: float = 0.3
) -> list[int]:
    if len(scores) == 0:
        return []
    order = np.argsort(scores)[::-1]
    keep: list[int] = []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / (areas[i] + areas[rest] - inter + 1e-6)
        order = rest[iou <= iou_threshold]
    return keep


def detect_faces_yunet(
    image: Image.Image,
    sess: Any,
    *,
    score_threshold: float = 0.65,
) -> list[tuple[float, float, float, float, float]]:
    """Detect faces via YuNet ONNX without OpenCV.

    Returns normalized ``(x1, y1, x2, y2, score)`` boxes in ``[0, 1]`` coords.
    """
    rgb = image.convert("RGB")
    src_w, src_h = rgb.size
    if src_w <= 0 or src_h <= 0:
        return []

    input_size = 640
    scale = min(input_size / src_w, input_size / src_h)
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))
    resized = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)

    # YuNet expects BGR float32 in [0, 255] placed top-left in 640x640 zero canvas.
    canvas = np.zeros((input_size, input_size, 3), dtype=np.float32)
    arr_rgb = np.asarray(resized, dtype=np.float32)
    canvas[:new_h, :new_w, :] = arr_rgb[..., ::-1]  # RGB -> BGR
    blob = np.ascontiguousarray(canvas.transpose(2, 0, 1)[np.newaxis, ...])

    input_name = sess.get_inputs()[0].name
    out_names = [o.name for o in sess.get_outputs()]
    outputs = dict(zip(out_names, sess.run(out_names, {input_name: blob}), strict=True))

    all_boxes: list[np.ndarray] = []
    all_scores: list[np.ndarray] = []

    for stride in (8, 16, 32):
        cls = np.clip(outputs[f"cls_{stride}"][0, :, 0], 0.0, 1.0)
        obj = np.clip(outputs[f"obj_{stride}"][0, :, 0], 0.0, 1.0)
        scores = np.sqrt(cls * obj)
        mask = scores >= score_threshold
        if not np.any(mask):
            continue

        idxs = np.nonzero(mask)[0]
        grid_w = input_size // stride
        gy = (idxs // grid_w).astype(np.float32)
        gx = (idxs % grid_w).astype(np.float32)
        bbox = outputs[f"bbox_{stride}"][0, idxs, :]

        cx = (gx + bbox[:, 0]) * stride
        cy = (gy + bbox[:, 1]) * stride
        bw = np.exp(np.clip(bbox[:, 2], -10.0, 10.0)) * stride
        bh = np.exp(np.clip(bbox[:, 3], -10.0, 10.0)) * stride

        x1 = np.clip((cx - bw * 0.5) / new_w, 0.0, 1.0)
        y1 = np.clip((cy - bh * 0.5) / new_h, 0.0, 1.0)
        x2 = np.clip((cx + bw * 0.5) / new_w, 0.0, 1.0)
        y2 = np.clip((cy + bh * 0.5) / new_h, 0.0, 1.0)
        all_boxes.append(np.stack([x1, y1, x2, y2], axis=1))
        all_scores.append(scores[idxs])

    if not all_boxes:
        return []

    boxes = np.concatenate(all_boxes, axis=0)
    scores = np.concatenate(all_scores, axis=0)
    keep = _nms_boxes(boxes, scores, iou_threshold=0.3)
    return [
        (
            float(boxes[i, 0]),
            float(boxes[i, 1]),
            float(boxes[i, 2]),
            float(boxes[i, 3]),
            float(scores[i]),
        )
        for i in keep
    ]


def _paint_face_boost(
    attention: np.ndarray, faces: list[tuple[float, float, float, float, float]]
) -> np.ndarray:
    """Boost detected faces (with forehead/hair headroom) on the attention map."""
    if not faces:
        return attention
    h, w = attention.shape
    out = attention.copy()
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    nx = (xx + 0.5) / float(w)
    ny = (yy + 0.5) / float(h)

    for x1, y1, x2, y2, score in faces:
        bw = max(0.02, x2 - x1)
        bh = max(0.02, y2 - y1)
        # Expand gently upward for hair/headroom and slightly around shoulders.
        cx = 0.5 * (x1 + x2)
        cy = 0.5 * (max(0.0, y1 - 0.30 * bh) + min(1.0, y2 + 0.10 * bh))
        rx = max(0.03, 0.70 * bw)
        ry = max(0.03, 0.75 * bh)
        gauss = np.exp(-0.5 * (((nx - cx) / rx) ** 2 + ((ny - cy) / ry) ** 2))
        out += (1.8 * score) * gauss
    return out


def compute_heuristic_attention_map(
    image: Image.Image, map_size: int = 160
) -> np.ndarray:
    """Fast pure-NumPy saliency fallback (Sobel edges + local contrast + skin prior)."""
    small = image.convert("RGB").resize((map_size, map_size), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    h, w, _ = arr.shape
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b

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

    inner = 0.45 * edges + 0.30 * local_var + 0.65 * skin
    inner = np.maximum(inner - float(np.percentile(inner, 50)), 0.0) ** 1.4
    out = np.zeros((h, w), dtype=np.float32)
    out[1:-1, 1:-1] = inner
    hi = float(out.max())
    return out / hi if hi > 1e-6 else np.full((h, w), 0.1, dtype=np.float32)


def compute_attention_map(
    image: Image.Image, *, models_dir: Path | None = None
) -> tuple[np.ndarray, str]:
    """Compute a 2D foreground/face attention map and return ``(map, backend_name)``."""
    u2_path = _find_model_file(U2NETP_FILENAME, models_dir)
    u2_sess = _get_ort_session(u2_path) if u2_path is not None else None
    if u2_sess is not None:
        attention = _run_u2netp(image, u2_sess)
        backend = "u2netp"
    else:
        attention = compute_heuristic_attention_map(image)
        backend = "heuristic"

    yunet_path = _find_model_file(YUNET_FILENAME, models_dir)
    yunet_sess = _get_ort_session(yunet_path) if yunet_path is not None else None
    if yunet_sess is not None:
        faces = detect_faces_yunet(image, yunet_sess)
        if faces:
            attention = _paint_face_boost(attention, faces)
            backend = f"{backend}+yunet"

    return attention, backend


def find_optimal_crop_center(
    attention: np.ndarray,
    src_size: tuple[int, int],
    target_size: tuple[int, int],
    *,
    border_penalty: float = 0.35,
    center_prior: float = 0.05,
) -> tuple[float, float]:
    """Find the normalized ``(fx, fy)`` crop center maximizing contained attention.

    Slides the exact target-aspect crop window across ``attention`` using O(N)
    prefix sums, penalizing high-attention pixels sliced across the crop border.
    Returns normalized focal coordinates ``(fx, fy)`` in ``[0, 1]`` representing
    the center of the winning crop window.
    """
    src_w, src_h = src_size
    tgt_w, tgt_h = target_size
    if src_w <= 0 or src_h <= 0 or tgt_w <= 0 or tgt_h <= 0:
        return (0.5, 0.45)

    map_h, map_w = attention.shape
    src_aspect = src_w / src_h
    tgt_aspect = tgt_w / tgt_h

    if abs(src_aspect - tgt_aspect) < 1e-3:
        return (0.5, 0.5)

    if src_aspect > tgt_aspect:
        # Horizontal crop (e.g., landscape photo on portrait frame).
        frac = tgt_aspect / src_aspect
        win = max(1, min(map_w, int(round(frac * map_w))))
        if win >= map_w:
            return (0.5, 0.5)
        col_mass = attention.sum(axis=0, dtype=np.float64)
        # Raised-cosine kernel rewards containing attention AND centering it with
        # balanced breathing room inside the crop (1.0 at center, 0.72 near edges).
        u = (np.arange(win, dtype=np.float64) + 0.5) / float(win)
        kernel = 0.72 + 0.28 * np.sin(np.pi * u)
        inside = np.convolve(col_mass, kernel[::-1], mode="valid")

        prefix = np.concatenate(([0.0], np.cumsum(col_mass)))
        n_pos = map_w - win + 1
        starts = np.arange(n_pos)
        # Penalize slicing straight through salient subjects on the left/right edges.
        band = max(1, min(4, win // 24))
        left_edge = prefix[starts + band] - prefix[starts]
        right_edge = prefix[starts + win] - prefix[starts + win - band]
        edge_cost = border_penalty * (win / float(2 * band)) * (left_edge + right_edge)

        centers = (starts + 0.5 * win) / float(map_w)
        max_in = float(inside.max())
        prior = (center_prior * max_in) * (1.0 - 4.0 * (centers - 0.5) ** 2)

        best = int(np.argmax(inside - edge_cost + prior))
        fx = float((best + 0.5 * win) / float(map_w))
        return (max(0.0, min(1.0, fx)), 0.5)

    # Vertical crop (e.g., portrait photo on landscape frame).
    frac = src_aspect / tgt_aspect
    win = max(1, min(map_h, int(round(frac * map_h))))
    if win >= map_h:
        return (0.5, 0.5)
    row_mass = attention.sum(axis=1, dtype=np.float64)
    u = (np.arange(win, dtype=np.float64) + 0.5) / float(win)
    kernel = 0.72 + 0.28 * np.sin(np.pi * u)
    inside = np.convolve(row_mass, kernel[::-1], mode="valid")

    prefix = np.concatenate(([0.0], np.cumsum(row_mass)))
    n_pos = map_h - win + 1
    starts = np.arange(n_pos)
    band = max(1, min(4, win // 24))
    top_edge = prefix[starts + band] - prefix[starts]
    bottom_edge = prefix[starts + win] - prefix[starts + win - band]
    edge_cost = border_penalty * (win / float(2 * band)) * (top_edge + bottom_edge)

    centers = (starts + 0.5 * win) / float(map_h)
    max_in = float(inside.max())
    # Gentle upper-third preference (0.44) so heads/horizons stay framed naturally.
    prior = (center_prior * max_in) * (1.0 - 4.0 * (centers - 0.44) ** 2)

    best = int(np.argmax(inside - edge_cost + prior))
    fy = float((best + 0.5 * win) / float(map_h))
    return (0.5, max(0.0, min(1.0, fy)))


def estimate_smart_crop_center(
    image: Image.Image,
    target_size: tuple[int, int],
    *,
    models_dir: Path | None = None,
) -> tuple[float, float, str]:
    """Compute the optimal ``(fx, fy)`` crop center for ``image`` -> ``target_size``."""
    attention, backend = compute_attention_map(image, models_dir=models_dir)
    fx, fy = find_optimal_crop_center(attention, image.size, target_size)
    return (fx, fy, backend)
