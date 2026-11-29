"""Local directory photo source for folders, offline fixtures, and testing."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from pathlib import Path

from ..db import PhotoDB
from .base import SyncResult, extract_image_metadata

log = logging.getLogger(__name__)

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}


class LocalDirSource:
    """Scan a local directory of photos and sync metadata into SQLite."""

    name = "local"

    def __init__(self, directory: Path, db: PhotoDB) -> None:
        self.directory = directory
        self.db = db

    def sync(self) -> SyncResult:
        if not self.directory or not self.directory.is_dir():
            return SyncResult(
                source=self.name,
                ok=False,
                error=f"Local directory does not exist: {self.directory}",
            )

        existing_map = {
            p.guid: p for p in self.db.list_photos(include_hidden=True, source=self.name)
        }
        seen_guids: set[str] = set()
        added: list[str] = []

        for path in sorted(self.directory.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTS:
                continue
            rel = str(path.relative_to(self.directory))
            guid = "local-" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]
            seen_guids.add(guid)

            stat = path.stat()
            checksum = f"{stat.st_size}:{stat.st_mtime_ns}"
            existing = existing_map.get(guid)
            if existing is not None and existing.checksum == checksum:
                continue

            try:
                meta = extract_image_metadata(path)
            except Exception as exc:
                log.warning("Skipping unreadable image %s: %s", path, exc)
                continue

            mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            caption = str(meta["description"] or "").strip() or path.stem.replace("_", " ")
            _, is_new = self.db.upsert_photo(
                guid=guid,
                source=self.name,
                local_path=str(path),
                checksum=checksum,
                stream_name=self.directory.name,
                caption=caption,
                date_created=mtime_iso,
                exif_date=str(meta["exif_date"] or ""),
                width=int(meta["width"] or 0),
                height=int(meta["height"] or 0),
            )
            if is_new:
                added.append(guid)

        pruned: list[str] = []
        for guid, existing in existing_map.items():
            if guid in seen_guids or existing.pinned:
                continue
            self.db.delete_photo(guid)
            pruned.append(guid)

        total = len(self.db.list_photos(include_hidden=False, source=self.name))
        return SyncResult(
            source=self.name,
            ok=True,
            total=total,
            added=added,
            pruned=pruned,
            stream_name=self.directory.name,
        )
