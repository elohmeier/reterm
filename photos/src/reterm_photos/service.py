"""Main PhotoFrameService orchestrating sources, deck, rendering, staging, and MQTT."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .config import AppConfig
from .db import PhotoDB, PhotoRecord
from .imaging import (
    DITHER_PRESETS,
    dither_image,
    frame_geometry,
    frame_photos,
    load_palette,
    pack_frame,
    render_preview,
)
from .imaging.framing import open_photo
from .imaging.saliency import estimate_smart_crop_center
from .ota import FleetOtaManager
from .publisher import MqttPublisher, build_pages_command, resolve_encoding
from .scheduler import (
    DeckSlot,
    RotationDeck,
    build_schedule_payload,
    current_due_slot_key,
)
from .sources import ICloudSharedAlbumSource, LocalDirSource, SyncResult, extract_image_metadata
from .staging import FrameStager, HttpStager, SshStager

log = logging.getLogger(__name__)

VALID_FRAMING_MODES = {"auto_diptych", "mat", "smart_crop"}
VALID_ORIENTATIONS = {"portrait", "landscape"}
VALID_PRESETS = set(DITHER_PRESETS.keys())


class PhotoFrameService:
    """Coordinates photo syncing, framing/dithering, staging, MQTT, and Web UI actions."""

    def __init__(
        self,
        config: AppConfig,
        *,
        db: PhotoDB | None = None,
        stager: FrameStager | None = None,
        publisher: MqttPublisher | None = None,
        icloud_client=None,
    ) -> None:
        self.config = config
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.config.originals_dir.mkdir(parents=True, exist_ok=True)
        self.config.rendered_dir.mkdir(parents=True, exist_ok=True)
        self.config.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.config.uploads_dir.mkdir(parents=True, exist_ok=True)

        self.db = db or PhotoDB(config.db_path)
        self.frame_token = self.db.ensure_frame_token(config.frame_token)
        self.deck = RotationDeck(self.db)
        self._icloud_client = icloud_client
        self._op_lock = threading.RLock()

        if stager is not None:
            self.stager: FrameStager = stager
        elif config.staging_mode == "ssh":
            self.stager = SshStager(
                target=config.ssh_target,
                identity=config.ssh_key,
                known_hosts=config.ssh_known_hosts,
                public_base_url=config.public_base_url,
                rendered_dir=config.rendered_dir,
            )
        else:
            self.stager = HttpStager(
                rendered_dir=config.rendered_dir,
                public_base_url=config.public_base_url,
                frame_token=self.frame_token,
            )

        self.publisher = publisher or MqttPublisher(
            host=config.mqtt_host,
            port=config.mqtt_port,
            username=config.mqtt_username,
            password=config.mqtt_password,
            device_id=config.device_id,
            discovery_prefix=config.mqtt_discovery_prefix,
            configuration_url=config.ui_url,
            on_frame_state=self._handle_frame_state,
            on_control_command=self._handle_mqtt_control,
            on_fleet_state=self._handle_fleet_state,
            on_fleet_ota=self._handle_fleet_ota,
            on_fleet_event=self._handle_fleet_event,
            on_fleet_install=self._handle_fleet_install,
            on_connected=self._handle_mqtt_connected,
        )

        self.ota = FleetOtaManager(
            db=self.db,
            stager=self.stager,
            publish_fn=self._publish_raw_mqtt,
            discovery_prefix=config.mqtt_discovery_prefix,
            ota_base_url=config.ota_base_url,
            enabled=config.ota_enabled,
        )

        self._bg_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    # ---------------------------------------------------------------- settings

    def get_settings(self) -> dict[str, Any]:
        overrides = self.db.get_kv("settings") or {}
        if not isinstance(overrides, dict):
            overrides = {}
        return {
            "device_id": self.config.device_id,
            "device_model": self.config.device_model,
            "orientation": overrides.get("orientation", self.config.orientation),
            "framing_mode": overrides.get("framing_mode", self.config.framing_mode),
            "dither_preset": overrides.get("dither_preset", self.config.dither_preset),
            "show_captions": bool(
                overrides.get("show_captions", self.config.show_captions)
            ),
            "paused": bool(overrides.get("paused", False)),
            "schedule_times": list(
                overrides.get("schedule_times", self.config.schedule_times)
            ),
            "timezone": overrides.get("timezone", self.config.timezone),
            "icloud_album": overrides.get("icloud_album", self.config.icloud_album),
            "local_dir": self.config.local_dir,
            "encoding": overrides.get("encoding", self.config.encoding),
            "staging_mode": self.config.staging_mode,
        }

    def update_settings(self, patch: dict[str, Any], *, republish: bool = True) -> dict[str, Any]:
        with self._op_lock:
            overrides = self.db.get_kv("settings") or {}
            if not isinstance(overrides, dict):
                overrides = {}
            album_changed = False

            if "orientation" in patch and patch["orientation"] in VALID_ORIENTATIONS:
                overrides["orientation"] = patch["orientation"]
            if "framing_mode" in patch and patch["framing_mode"] in VALID_FRAMING_MODES:
                overrides["framing_mode"] = patch["framing_mode"]
            if "dither_preset" in patch and patch["dither_preset"] in VALID_PRESETS:
                overrides["dither_preset"] = patch["dither_preset"]
            if "show_captions" in patch:
                overrides["show_captions"] = bool(patch["show_captions"])
            if "paused" in patch:
                overrides["paused"] = bool(patch["paused"])
            if "timezone" in patch and isinstance(patch["timezone"], str) and patch["timezone"].strip():
                overrides["timezone"] = patch["timezone"].strip()
            if "encoding" in patch and patch["encoding"] in {"auto", "r6pack", "raw"}:
                overrides["encoding"] = patch["encoding"]
            if "schedule_times" in patch:
                raw = patch["schedule_times"]
                if isinstance(raw, str):
                    times = [t.strip() for t in raw.split(",") if t.strip()]
                elif isinstance(raw, list):
                    times = [str(t).strip() for t in raw if str(t).strip()]
                else:
                    times = []
                valid_times = [t for t in times if re.fullmatch(r"[0-2]\d:[0-5]\d", t)]
                if valid_times:
                    overrides["schedule_times"] = valid_times
            if "icloud_album" in patch and isinstance(patch["icloud_album"], str):
                new_val = patch["icloud_album"].strip()
                if new_val != overrides.get("icloud_album", self.config.icloud_album):
                    overrides["icloud_album"] = new_val
                    album_changed = True

            self.db.set_kv("settings", overrides)
            if album_changed:
                self.sync_sources(publish=republish)
            elif republish:
                self.publish_deck()
            return self.get_settings()

    def effective_encoding(self) -> str:
        settings = self.get_settings()
        frame_state = self.db.get_kv("frame_state") or {}
        return resolve_encoding(
            settings["encoding"], settings["device_model"], frame_state
        )

    # ---------------------------------------------------------------- MQTT callbacks

    def _publish_raw_mqtt(self, topic: str, payload: bytes | str, retain: bool = True) -> bool:
        pub_raw = getattr(self.publisher, "publish_raw", None)
        if callable(pub_raw):
            return bool(pub_raw(topic, payload, retain))
        return False

    def _handle_mqtt_connected(self) -> None:
        self.ota.on_mqtt_connected()

    def _handle_fleet_state(self, frame_id: str, state: dict[str, Any]) -> None:
        self.ota.handle_frame_state(frame_id, state)

    def _handle_fleet_ota(self, frame_id: str, payload: bytes) -> None:
        self.ota.handle_retained_ota(frame_id, payload)

    def _handle_fleet_event(self, frame_id: str, event: dict[str, Any]) -> None:
        self.ota.handle_frame_event(frame_id, event)

    def _handle_fleet_install(self, frame_id: str, value: str) -> None:
        self.ota.handle_install_command(frame_id, value)

    def _handle_frame_state(self, state: dict[str, Any]) -> None:
        prev_encoding = self.effective_encoding()
        state_with_ts = dict(state)
        state_with_ts["_received_at"] = time.time()
        self.db.set_kv("frame_state", state_with_ts)
        new_encoding = self.effective_encoding()
        if new_encoding != prev_encoding:
            log.info("Negotiated encoding changed %s -> %s; republishing", prev_encoding, new_encoding)
            self.publish_deck(force=True)

    def _handle_mqtt_control(self, action: str, value: str) -> None:
        log.info("MQTT control command: %s = %r", action, value)
        if action == "next":
            self.next_photo()
        elif action == "prev":
            self.prev_photo()
        elif action == "sync":
            self.sync_sources(publish=True)
        elif action == "hide_current":
            self.hide_current()
        elif action == "pause/set":
            self.update_settings({"paused": value.upper() == "ON"})
        elif action == "framing_mode/set":
            self.update_settings({"framing_mode": value})
        elif action == "dither_preset/set":
            self.update_settings({"dither_preset": value})
        elif action == "orientation/set":
            self.update_settings({"orientation": value})

    # ---------------------------------------------------------------- sync & uploads

    def sync_sources(self, *, publish: bool = True) -> dict[str, Any]:
        with self._op_lock:
            settings = self.get_settings()
            results: list[SyncResult] = []
            added_guids: list[str] = []

            album_ref = settings["icloud_album"].strip()
            if album_ref:
                try:
                    src = ICloudSharedAlbumSource(
                        album_ref,
                        self.db,
                        self.config.originals_dir,
                        client=self._icloud_client,
                    )
                    res = src.sync()
                except Exception as exc:
                    res = SyncResult(source="icloud", ok=False, error=str(exc))
                results.append(res)
                added_guids.extend(res.added)

            if settings["local_dir"]:
                local_src = LocalDirSource(Path(settings["local_dir"]), self.db)
                res = local_src.sync()
                results.append(res)
                added_guids.extend(res.added)

            ok = all(r.ok for r in results) if results else True
            errors = [r.error for r in results if r.error]
            stream_name = next((r.stream_name for r in results if r.stream_name), "")
            now_iso = datetime.now(UTC).isoformat()
            sync_state = {
                "last_sync": now_iso,
                "status": "ok" if ok else "error",
                "error": "; ".join(errors),
                "added": len(added_guids),
                "pruned": sum(len(r.pruned) for r in results),
                "stream_name": stream_name,
            }
            self.db.set_kv("sync_state", sync_state)

            photos = self.db.list_photos(include_hidden=False)
            self.deck.sync_deck(
                photos,
                model=settings["device_model"],
                orientation=settings["orientation"],
                framing_mode=settings["framing_mode"],
                new_photo_guids=added_guids,
            )

            if publish:
                self.publish_deck()
            return sync_state

    def upload_photo(self, filename: str, content: bytes, *, caption: str = "") -> PhotoRecord:
        with self._op_lock:
            digest = hashlib.sha256(content).hexdigest()
            suffix = Path(filename).suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}:
                suffix = ".jpg"
            guid = f"manual-{digest[:16]}"
            dest = self.config.uploads_dir / f"{guid}{suffix}"
            tmp = dest.with_suffix(suffix + ".tmp")
            tmp.write_bytes(content)
            os.replace(tmp, dest)

            meta = extract_image_metadata(dest)
            now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            final_caption = (
                caption.strip()
                or str(meta["description"] or "").strip()
                or Path(filename).stem
            )
            record, is_new = self.db.upsert_photo(
                guid=guid,
                source="manual",
                local_path=str(dest),
                checksum=digest,
                stream_name="Uploads",
                caption=final_caption,
                date_created=now_iso,
                exif_date=str(meta["exif_date"] or ""),
                width=int(meta["width"] or 0),
                height=int(meta["height"] or 0),
            )
            settings = self.get_settings()
            photos = self.db.list_photos(include_hidden=False)
            self.deck.sync_deck(
                photos,
                model=settings["device_model"],
                orientation=settings["orientation"],
                framing_mode=settings["framing_mode"],
                new_photo_guids=[guid] if is_new else [],
            )
            self.publish_deck()
            return record

    # ---------------------------------------------------------------- rendering

    def _slot_caption(self, records: list[PhotoRecord]) -> str:
        parts: list[str] = []
        for rec in records:
            label = rec.caption.strip()
            date_src = (rec.exif_date or rec.date_created)[:10]
            if label and date_src and date_src not in label:
                parts.append(f"{label} · {date_src}")
            elif label:
                parts.append(label)
            elif date_src:
                parts.append(date_src)
        return "   |   ".join(parts)

    def _resolve_focal_point(
        self,
        rec: PhotoRecord,
        img: Image.Image,
        target_size: tuple[int, int],
        override: tuple[float, float] | None = None,
    ) -> tuple[float, float]:
        if override is not None:
            return override
        if rec.focal_x is not None and rec.focal_y is not None:
            return (rec.focal_x, rec.focal_y)

        # Cache neural attention focal point per photo + aspect ratio so U2-Net/YuNet
        # runs once per photo instead of on every render/preview tweak.
        aspect_key = f"{target_size[0]}x{target_size[1]}"
        cache_key = f"{rec.guid}:{rec.checksum}:{aspect_key}"
        cache = self.db.get_kv("auto_focal_cache")
        if isinstance(cache, dict) and isinstance(cache.get(cache_key), list):
            entry = cache[cache_key]
            if len(entry) == 2:
                return (float(entry[0]), float(entry[1]))

        fx, fy, backend = estimate_smart_crop_center(img, target_size)
        log.debug(
            "Auto focal point for %s (%s) via %s: (%.3f, %.3f)",
            rec.guid,
            aspect_key,
            backend,
            fx,
            fy,
        )
        next_cache = dict(cache) if isinstance(cache, dict) else {}
        next_cache[cache_key] = [round(fx, 4), round(fy, 4)]
        self.db.set_kv("auto_focal_cache", next_cache)
        return (fx, fy)

    def render_slot(
        self,
        slot: DeckSlot,
        *,
        encoding: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Frame, dither, and wire-pack a DeckSlot, returning bytes, sha256, and previews."""
        cfg = settings or self.get_settings()
        model = cfg["device_model"]
        orientation = cfg["orientation"]
        enc = encoding or self.effective_encoding()
        geom = frame_geometry(model, orientation)
        palette = load_palette(
            model, str(self.config.profile_path) if self.config.profile_path else None
        )

        records = [
            rec for guid in slot.photo_guids if (rec := self.db.get_photo(guid)) is not None
        ]
        if not records:
            raise FileNotFoundError(f"No photos found for slot {slot.slot_id}")

        pil_images = [open_photo(Path(r.local_path)) for r in records]
        mode = (
            records[0].framing_override or cfg["framing_mode"]
            if len(records) == 1
            else "auto_diptych"
        )
        focal_points = [
            self._resolve_focal_point(r, img, geom.canvas_size)
            for r, img in zip(records, pil_images, strict=True)
        ]
        preset = records[0].preset_override or cfg["dither_preset"]
        caption = self._slot_caption(records)

        framed = frame_photos(
            pil_images,
            mode=mode,
            canvas_size=geom.canvas_size,
            focal_points=focal_points,
            caption=caption,
            show_captions=cfg["show_captions"],
        )
        indices = dither_image(framed, palette, preset_name=preset)
        packed, sha256 = pack_frame(
            indices, model=model, encoding=enc, orientation=orientation
        )
        working_preview = render_preview(indices, palette, proof="working")
        measured_preview = render_preview(indices, palette, proof="measured")

        return {
            "packed": packed,
            "sha256": sha256,
            "encoding": enc,
            "framed": framed,
            "working": working_preview,
            "measured": measured_preview,
            "caption": caption or slot.title,
        }

    def render_photo_preview_bytes(
        self,
        guid: str,
        *,
        proof: str = "working",
        framing_mode: str | None = None,
        dither_preset: str | None = None,
        focal_x: float | None = None,
        focal_y: float | None = None,
        max_side: int = 800,
    ) -> bytes:
        """Render a fast preview JPEG/PNG for the per-photo modal (supports unsaved overrides)."""
        rec = self.db.get_photo(guid)
        if rec is None:
            raise FileNotFoundError(f"Unknown photo {guid}")
        cfg = self.get_settings()
        geom = frame_geometry(cfg["device_model"], cfg["orientation"])
        palette = load_palette(
            cfg["device_model"],
            str(self.config.profile_path) if self.config.profile_path else None,
        )
        img = open_photo(Path(rec.local_path))

        # Scale down proportionally for snappy interactive modal previews while keeping aspect exact.
        cw, ch = geom.canvas_size
        scale = min(1.0, max_side / max(cw, ch))
        preview_size = (
            max(60, int(round(cw * scale)) // 2 * 2),
            max(60, int(round(ch * scale)) // 2 * 2),
        )
        override_fp = (
            (focal_x, focal_y)
            if (focal_x is not None and focal_y is not None)
            else None
        )
        fp = self._resolve_focal_point(rec, img, geom.canvas_size, override=override_fp)
        mode = framing_mode or rec.framing_override or cfg["framing_mode"]
        preset = dither_preset or rec.preset_override or cfg["dither_preset"]

        framed = frame_photos(
            [img],
            mode=mode,
            canvas_size=preview_size,
            focal_points=[fp],
            caption=self._slot_caption([rec]),
            show_captions=cfg["show_captions"],
        )
        if proof == "original":
            out_img = framed
        else:
            indices = dither_image(framed, palette, preset_name=preset)
            out_img = render_preview(
                indices,
                palette,
                proof="measured" if proof == "measured" else "working",
            )
        buf = io.BytesIO()
        out_img.save(buf, format="JPEG", quality=88)
        return buf.getvalue()

    def thumbnail_path(self, guid: str) -> Path:
        rec = self.db.get_photo(guid)
        if rec is None:
            raise FileNotFoundError(f"Unknown photo {guid}")
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", guid)
        thumb = self.config.thumbs_dir / f"{safe}.jpg"
        if not thumb.is_file():
            img = open_photo(Path(rec.local_path))
            img = ImageOps.fit(img, (360, 360), method=Image.Resampling.LANCZOS)
            tmp = thumb.with_suffix(".jpg.tmp")
            img.save(tmp, format="JPEG", quality=82)
            os.replace(tmp, thumb)
        return thumb

    # ---------------------------------------------------------------- publish

    def _slot_signature(self, slot: DeckSlot, cfg: dict[str, Any], encoding: str) -> str:
        parts = [
            "v2-smartcrop",
            slot.slot_id,
            cfg["device_model"],
            cfg["orientation"],
            cfg["framing_mode"],
            cfg["dither_preset"],
            str(cfg["show_captions"]),
            encoding,
        ]
        for guid in slot.photo_guids:
            rec = self.db.get_photo(guid)
            if rec:
                parts.append(
                    f"{rec.guid}:{rec.checksum}:{rec.framing_override}:{rec.preset_override}:{rec.focal_x}:{rec.focal_y}:{rec.caption}"
                )
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:20]

    def publish_deck(self, *, force: bool = False) -> dict[str, Any]:
        """Render & stage the rolling 5-page window and publish MQTT cmd, schedule, and HA state."""
        with self._op_lock:
            cfg = self.get_settings()
            photos = self.db.list_photos(include_hidden=False)
            window = self.deck.current_window(
                photos,
                model=cfg["device_model"],
                orientation=cfg["orientation"],
                framing_mode=cfg["framing_mode"],
            )
            encoding = self.effective_encoding()
            now = datetime.now(UTC)

            if not window:
                state_payload = self._build_companion_state(cfg, photos, None)
                self.publisher.publish_companion_state(state_payload)
                return {"published": False, "pages": [], "encoding": encoding}

            prev_published = self.db.get_kv("published_pages") or {}
            next_published: dict[str, dict[str, str]] = {}
            pages_spec: list[dict[str, str]] = []
            changed_pages: list[str] = []
            home_caption = ""
            mqtt_jpeg: bytes | None = None

            for page_name, title, slot in window:
                sig = self._slot_signature(slot, cfg, encoding)
                cached = prev_published.get(page_name) if isinstance(prev_published, dict) else None
                bin_cached = self.config.rendered_dir / f"{page_name}.bin"

                if (
                    not force
                    and isinstance(cached, dict)
                    and cached.get("sig") == sig
                    and cached.get("sha256")
                    and cached.get("url")
                    and (self.config.staging_mode == "ssh" or bin_cached.is_file())
                ):
                    url = cached["url"]
                    sha = cached["sha256"]
                    next_published[page_name] = cached
                    if page_name == "today":
                        home_caption = cached.get("caption", slot.title)
                else:
                    rendered = self.render_slot(slot, encoding=encoding, settings=cfg)
                    url = self.stager.stage(page_name, rendered["packed"])
                    sha = rendered["sha256"]
                    changed_pages.append(page_name)
                    # Save preview images for Web UI & HA MQTT image entity.
                    self._save_page_previews(page_name, rendered)
                    if page_name == "today":
                        home_caption = rendered["caption"]
                        buf = io.BytesIO()
                        preview_copy = rendered["working"].copy()
                        preview_copy.thumbnail((600, 800), Image.Resampling.LANCZOS)
                        preview_copy.save(buf, format="JPEG", quality=82)
                        mqtt_jpeg = buf.getvalue()
                    next_published[page_name] = {
                        "sig": sig,
                        "sha256": sha,
                        "url": url,
                        "caption": rendered["caption"],
                        "slot_id": slot.slot_id,
                    }

                pages_spec.append(
                    {
                        "name": page_name,
                        "title": title,
                        "url": url,
                        "sha256": sha,
                    }
                )

            home_sha = pages_spec[0]["sha256"]
            schedule = build_schedule_payload(
                now, cfg["schedule_times"], cfg["timezone"], home_sha256=home_sha
            )

            published_cmd: dict[str, Any] | None = None
            if force or changed_pages or set(prev_published.keys()) != set(next_published.keys()):
                published_cmd = build_pages_command(
                    pages_spec, encoding=encoding, issued=int(now.timestamp())
                )
                self.publisher.publish_pages_command(published_cmd)
                self.db.set_kv("published_pages", next_published)
                self.db.set_kv("last_command", published_cmd)

            self.publisher.publish_schedule(schedule)
            self.db.set_kv("last_schedule", schedule)

            state_payload = self._build_companion_state(
                cfg, photos, home_caption or window[0][2].title
            )
            self.publisher.publish_companion_state(state_payload)
            if mqtt_jpeg is None:
                cached_preview = self.config.rendered_dir / "today-working.jpg"
                if cached_preview.is_file():
                    with Image.open(cached_preview) as prev_img:
                        copy = prev_img.convert("RGB")
                        copy.thumbnail((600, 800), Image.Resampling.LANCZOS)
                        buf = io.BytesIO()
                        copy.save(buf, format="JPEG", quality=82)
                        mqtt_jpeg = buf.getvalue()
            if mqtt_jpeg is not None:
                self.publisher.publish_preview_jpeg(mqtt_jpeg)

            return {
                "published": True,
                "changed": changed_pages,
                "encoding": encoding,
                "pages": pages_spec,
                "command": published_cmd,
                "schedule": schedule,
            }

    def _save_page_previews(self, page_name: str, rendered: dict[str, Any]) -> None:
        for variant in ("framed", "working", "measured"):
            img: Image.Image = rendered[variant]
            thumb = img.copy()
            thumb.thumbnail((800, 1067), Image.Resampling.LANCZOS)
            dest = self.config.rendered_dir / f"{page_name}-{variant}.jpg"
            tmp = dest.with_suffix(".jpg.tmp")
            thumb.save(tmp, format="JPEG", quality=86)
            os.replace(tmp, dest)

    def _build_companion_state(
        self, cfg: dict[str, Any], photos: list[PhotoRecord], current_title: str | None
    ) -> dict[str, Any]:
        sync_state = self.db.get_kv("sync_state") or {}
        return {
            "current_photo": current_title or "No photos",
            "album_count": len(photos),
            "last_sync": sync_state.get("last_sync") or datetime.now(UTC).isoformat(),
            "sync_status": sync_state.get("status") or "idle",
            "paused": cfg["paused"],
            "framing_mode": cfg["framing_mode"],
            "dither_preset": cfg["dither_preset"],
            "orientation": cfg["orientation"],
        }

    # ---------------------------------------------------------------- navigation

    def next_photo(self) -> dict[str, Any]:
        with self._op_lock:
            cfg = self.get_settings()
            photos = self.db.list_photos(include_hidden=False)
            # Clear pin if user explicitly asks for Next photo.
            for p in photos:
                if p.pinned:
                    self.db.update_photo_controls(p.guid, pinned=False)
            photos = self.db.list_photos(include_hidden=False)
            self.deck.advance(
                photos,
                step=1,
                model=cfg["device_model"],
                orientation=cfg["orientation"],
                framing_mode=cfg["framing_mode"],
            )
            return self.publish_deck()

    def prev_photo(self) -> dict[str, Any]:
        with self._op_lock:
            cfg = self.get_settings()
            photos = self.db.list_photos(include_hidden=False)
            for p in photos:
                if p.pinned:
                    self.db.update_photo_controls(p.guid, pinned=False)
            photos = self.db.list_photos(include_hidden=False)
            self.deck.advance(
                photos,
                step=-1,
                model=cfg["device_model"],
                orientation=cfg["orientation"],
                framing_mode=cfg["framing_mode"],
            )
            return self.publish_deck()

    def hide_current(self) -> dict[str, Any]:
        with self._op_lock:
            cfg = self.get_settings()
            photos = self.db.list_photos(include_hidden=False)
            window = self.deck.current_window(
                photos,
                model=cfg["device_model"],
                orientation=cfg["orientation"],
                framing_mode=cfg["framing_mode"],
            )
            if window:
                for guid in window[0][2].photo_guids:
                    self.db.update_photo_controls(guid, hidden=True, pinned=False)
            return self.publish_deck()

    def update_photo(self, guid: str, patch: dict[str, Any]) -> PhotoRecord | None:
        with self._op_lock:
            if patch.get("pinned") is True:
                # Single active pin keeps UX predictable.
                for p in self.db.list_photos(include_hidden=True):
                    if p.pinned and p.guid != guid:
                        self.db.update_photo_controls(p.guid, pinned=False)
            kwargs: dict[str, Any] = {}
            if "pinned" in patch:
                kwargs["pinned"] = bool(patch["pinned"])
            if "hidden" in patch:
                kwargs["hidden"] = bool(patch["hidden"])
                if patch["hidden"]:
                    kwargs["pinned"] = False
            if "framing_override" in patch:
                val = patch["framing_override"]
                kwargs["framing_override"] = val if val in VALID_FRAMING_MODES else None
            if "preset_override" in patch:
                val = patch["preset_override"]
                kwargs["preset_override"] = val if val in VALID_PRESETS else None
            if "focal_x" in patch:
                kwargs["focal_x"] = (
                    float(patch["focal_x"]) if patch["focal_x"] is not None else None
                )
            if "focal_y" in patch:
                kwargs["focal_y"] = (
                    float(patch["focal_y"]) if patch["focal_y"] is not None else None
                )
            if "caption" in patch:
                kwargs["caption"] = str(patch["caption"] or "")

            rec = self.db.update_photo_controls(guid, **kwargs)
            if rec is not None:
                self.publish_deck()
            return rec

    def show_photo_now(self, guid: str) -> dict[str, Any]:
        with self._op_lock:
            cfg = self.get_settings()
            photos = self.db.list_photos(include_hidden=False)
            self.deck.select_photo(
                guid,
                photos,
                model=cfg["device_model"],
                orientation=cfg["orientation"],
                framing_mode=cfg["framing_mode"],
            )
            return self.publish_deck()

    # ---------------------------------------------------------------- status

    def status_snapshot(self) -> dict[str, Any]:
        cfg = self.get_settings()
        all_photos = self.db.list_photos(include_hidden=True)
        active_photos = [p for p in all_photos if not p.hidden]
        window = self.deck.current_window(
            active_photos,
            model=cfg["device_model"],
            orientation=cfg["orientation"],
            framing_mode=cfg["framing_mode"],
        )
        frame_state = self.db.get_kv("frame_state") or {}
        sync_state = self.db.get_kv("sync_state") or {}
        last_schedule = self.db.get_kv("last_schedule") or {}
        published_pages = self.db.get_kv("published_pages") or {}
        next_wake = None
        if isinstance(last_schedule.get("wake"), list) and last_schedule["wake"]:
            now_ep = int(time.time())
            future = [w for w in last_schedule["wake"] if w > now_ep]
            next_wake = future[0] if future else last_schedule["wake"][0]

        window_view = []
        for page_name, title, slot in window:
            pub = published_pages.get(page_name, {}) if isinstance(published_pages, dict) else {}
            window_view.append(
                {
                    "name": page_name,
                    "title": title,
                    "slot_id": slot.slot_id,
                    "kind": slot.kind,
                    "photo_guids": list(slot.photo_guids),
                    "caption": pub.get("caption") or slot.title,
                    "sha256": pub.get("sha256", ""),
                }
            )

        return {
            "settings": cfg,
            "encoding": self.effective_encoding(),
            "mqtt_connected": self.publisher.connected,
            "counts": {
                "total": len(all_photos),
                "active": len(active_photos),
                "hidden": len(all_photos) - len(active_photos),
            },
            "sync": sync_state,
            "frame": {
                "device_id": cfg["device_id"],
                "battery_pct": frame_state.get("battery_pct"),
                "battery_mv": frame_state.get("battery_mv"),
                "rssi": frame_state.get("rssi"),
                "page": frame_state.get("page"),
                "encodings": frame_state.get("encodings"),
                "fw": frame_state.get("fw"),
                "last_seen": frame_state.get("_received_at"),
                "next_wake": next_wake,
            },
            "window": window_view,
            "fleet_ota": self.ota.snapshot(),
        }

    # ---------------------------------------------------------------- background loop

    def check_scheduled_rotation(self, now: datetime | None = None) -> bool:
        """Advance the deck once when a scheduled HH:MM slot is reached and not paused."""
        cfg = self.get_settings()
        if cfg["paused"]:
            return False
        ts = now or datetime.now(UTC)
        slot_key = current_due_slot_key(ts, cfg["schedule_times"], cfg["timezone"])
        if not slot_key:
            return False
        if self.deck.last_rotation_slot() == slot_key:
            return False
        self.deck.mark_rotation_slot(slot_key)
        # On very first boot without prior rotation slot, keep today rather than skipping photo 0.
        photos = self.db.list_photos(include_hidden=False)
        if not photos:
            return False
        if any(p.pinned for p in photos):
            self.publish_deck()
            return False
        self.next_photo()
        return True

    async def start(self) -> None:
        self.publisher.start()
        if self.config.enable_background_loops:
            self._stop_event = asyncio.Event()
            self._bg_task = asyncio.create_task(self._background_loop())

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._bg_task is not None:
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
            self._bg_task = None
        self.publisher.stop()
        self.db.close()

    async def _background_loop(self) -> None:
        assert self._stop_event is not None
        # Initial sync & publish + fleet firmware release check shortly after startup.
        await asyncio.to_thread(self.sync_sources, publish=True)
        if self.config.ota_enabled:
            await asyncio.to_thread(self.ota.check_releases)
        last_sync = time.monotonic()
        last_ota_check = time.monotonic()
        sync_period = max(60, self.config.sync_interval_minutes * 60)
        ota_period = max(300, self.config.ota_check_minutes * 60)

        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
                break
            except TimeoutError:
                pass
            try:
                now_mono = time.monotonic()
                if now_mono - last_sync >= sync_period:
                    await asyncio.to_thread(self.sync_sources, publish=True)
                    last_sync = now_mono
                else:
                    await asyncio.to_thread(self.check_scheduled_rotation)
                if self.config.ota_enabled and now_mono - last_ota_check >= ota_period:
                    await asyncio.to_thread(self.ota.check_releases)
                    last_ota_check = now_mono
            except Exception as exc:
                log.warning("Background loop tick failed: %s", exc)
