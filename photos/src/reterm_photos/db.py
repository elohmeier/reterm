"""SQLite state store for photos, rotation deck, frame status, and settings."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class PhotoRecord:
    guid: str
    source: str  # icloud | local | manual
    local_path: str
    checksum: str = ""
    stream_name: str = ""
    caption: str = ""
    contributor: str = ""
    date_created: str = ""
    exif_date: str = ""
    width: int = 0
    height: int = 0
    orientation: str = "portrait"  # portrait | landscape | square
    pinned: bool = False
    hidden: bool = False
    framing_override: str | None = None
    preset_override: str | None = None
    focal_x: float | None = None
    focal_y: float | None = None
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "guid": self.guid,
            "source": self.source,
            "local_path": self.local_path,
            "checksum": self.checksum,
            "stream_name": self.stream_name,
            "caption": self.caption,
            "contributor": self.contributor,
            "date_created": self.date_created,
            "exif_date": self.exif_date,
            "width": self.width,
            "height": self.height,
            "orientation": self.orientation,
            "pinned": self.pinned,
            "hidden": self.hidden,
            "framing_override": self.framing_override,
            "preset_override": self.preset_override,
            "focal_x": self.focal_x,
            "focal_y": self.focal_y,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
        }


def classify_orientation(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "portrait"
    ratio = width / height
    if 0.85 <= ratio <= 1.18:
        return "square"
    return "landscape" if width > height else "portrait"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS photos (
    guid TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    local_path TEXT NOT NULL,
    checksum TEXT NOT NULL DEFAULT '',
    stream_name TEXT NOT NULL DEFAULT '',
    caption TEXT NOT NULL DEFAULT '',
    contributor TEXT NOT NULL DEFAULT '',
    date_created TEXT NOT NULL DEFAULT '',
    exif_date TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    orientation TEXT NOT NULL DEFAULT 'portrait',
    pinned INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0,
    framing_override TEXT,
    preset_override TEXT,
    focal_x REAL,
    focal_y REAL,
    first_seen_at REAL NOT NULL DEFAULT 0,
    last_seen_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class PhotoDB:
    """Thread-safe SQLite store."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_photo(self, row: sqlite3.Row) -> PhotoRecord:
        return PhotoRecord(
            guid=row["guid"],
            source=row["source"],
            local_path=row["local_path"],
            checksum=row["checksum"],
            stream_name=row["stream_name"],
            caption=row["caption"],
            contributor=row["contributor"],
            date_created=row["date_created"],
            exif_date=row["exif_date"],
            width=row["width"],
            height=row["height"],
            orientation=row["orientation"],
            pinned=bool(row["pinned"]),
            hidden=bool(row["hidden"]),
            framing_override=row["framing_override"],
            preset_override=row["preset_override"],
            focal_x=row["focal_x"],
            focal_y=row["focal_y"],
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
        )

    def get_photo(self, guid: str) -> PhotoRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM photos WHERE guid = ?", (guid,)
            ).fetchone()
            return self._row_to_photo(row) if row else None

    def list_photos(
        self, *, include_hidden: bool = True, source: str | None = None
    ) -> list[PhotoRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_hidden:
            clauses.append("hidden = 0")
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM photos {where} ORDER BY pinned DESC, first_seen_at DESC, guid ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_photo(r) for r in rows]

    def upsert_photo(
        self,
        *,
        guid: str,
        source: str,
        local_path: str,
        checksum: str = "",
        stream_name: str = "",
        caption: str = "",
        contributor: str = "",
        date_created: str = "",
        exif_date: str = "",
        width: int = 0,
        height: int = 0,
        now: float | None = None,
    ) -> tuple[PhotoRecord, bool]:
        """Insert or update photo metadata while preserving user flags/overrides.

        Returns (record, is_new).
        """
        ts = time.time() if now is None else now
        orientation = classify_orientation(width, height)
        with self._lock:
            existing = self.get_photo(guid)
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO photos (
                        guid, source, local_path, checksum, stream_name, caption,
                        contributor, date_created, exif_date, width, height,
                        orientation, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        guid,
                        source,
                        local_path,
                        checksum,
                        stream_name,
                        caption,
                        contributor,
                        date_created,
                        exif_date,
                        width,
                        height,
                        orientation,
                        ts,
                        ts,
                    ),
                )
                self._conn.commit()
                rec = self.get_photo(guid)
                assert rec is not None
                return rec, True

            self._conn.execute(
                """
                UPDATE photos SET
                    source = ?,
                    local_path = ?,
                    checksum = ?,
                    stream_name = ?,
                    caption = CASE WHEN ? != '' THEN ? ELSE caption END,
                    contributor = CASE WHEN ? != '' THEN ? ELSE contributor END,
                    date_created = CASE WHEN ? != '' THEN ? ELSE date_created END,
                    exif_date = CASE WHEN ? != '' THEN ? ELSE exif_date END,
                    width = CASE WHEN ? > 0 THEN ? ELSE width END,
                    height = CASE WHEN ? > 0 THEN ? ELSE height END,
                    orientation = ?,
                    last_seen_at = ?
                WHERE guid = ?
                """,
                (
                    source,
                    local_path,
                    checksum,
                    stream_name,
                    caption,
                    caption,
                    contributor,
                    contributor,
                    date_created,
                    date_created,
                    exif_date,
                    exif_date,
                    width,
                    width,
                    height,
                    height,
                    orientation if width > 0 and height > 0 else existing.orientation,
                    ts,
                    guid,
                ),
            )
            self._conn.commit()
            rec = self.get_photo(guid)
            assert rec is not None
            return rec, False

    def update_photo_controls(
        self,
        guid: str,
        *,
        pinned: bool | None = None,
        hidden: bool | None = None,
        framing_override: str | None = ...,  # type: ignore[assignment]
        preset_override: str | None = ...,  # type: ignore[assignment]
        focal_x: float | None = ...,  # type: ignore[assignment]
        focal_y: float | None = ...,  # type: ignore[assignment]
        caption: str | None = ...,  # type: ignore[assignment]
    ) -> PhotoRecord | None:
        with self._lock:
            existing = self.get_photo(guid)
            if existing is None:
                return None
            updates: list[str] = []
            params: list[Any] = []
            if pinned is not None:
                updates.append("pinned = ?")
                params.append(1 if pinned else 0)
            if hidden is not None:
                updates.append("hidden = ?")
                params.append(1 if hidden else 0)
            if framing_override is not ...:
                updates.append("framing_override = ?")
                params.append(framing_override or None)
            if preset_override is not ...:
                updates.append("preset_override = ?")
                params.append(preset_override or None)
            if focal_x is not ...:
                updates.append("focal_x = ?")
                params.append(focal_x)
            if focal_y is not ...:
                updates.append("focal_y = ?")
                params.append(focal_y)
            if caption is not ...:
                updates.append("caption = ?")
                params.append(caption or "")
            if updates:
                params.append(guid)
                self._conn.execute(
                    f"UPDATE photos SET {', '.join(updates)} WHERE guid = ?", params
                )
                self._conn.commit()
            return self.get_photo(guid)

    def delete_photo(self, guid: str) -> PhotoRecord | None:
        with self._lock:
            existing = self.get_photo(guid)
            if existing is None:
                return None
            self._conn.execute("DELETE FROM photos WHERE guid = ?", (guid,))
            self._conn.commit()
            return existing

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return default
            return json.loads(row["value"])

    def set_kv(self, key: str, value: Any) -> None:
        payload = json.dumps(value)
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, payload),
            )
            self._conn.commit()

    def ensure_frame_token(self, configured: str = "") -> str:
        if configured:
            self.set_kv("frame_token", configured)
            return configured
        existing = self.get_kv("frame_token")
        if isinstance(existing, str) and existing:
            return existing
        token = secrets.token_hex(12)
        self.set_kv("frame_token", token)
        return token
