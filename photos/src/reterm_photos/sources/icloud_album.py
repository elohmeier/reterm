"""Apple iCloud Shared Album source (Shared Streams webstream, 100% ADP-compatible)."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ..db import PhotoDB
from .base import SyncResult, extract_image_metadata

log = logging.getLogger(__name__)

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv"}
VIDEO_DERIVATIVE_KEYS = {"720p", "360p", "1080p", "2160p", "480p", "video"}

SHAREDSTREAMS_HEADERS = {
    "Content-Type": "text/plain",
    "Origin": "https://www.icloud.com",
    "Referer": "https://www.icloud.com/",
    "User-Agent": "reterm-photos/0.1 (+https://github.com/elohmeier/reterm)",
}


def parse_album_token(album_ref: str) -> str:
    """Extract the Shared Album token from a full iCloud URL or bare token."""
    raw = album_ref.strip()
    if not raw:
        return ""
    if "#" in raw:
        fragment = raw.split("#", 1)[1].strip()
        # Strip any trailing query/path garbage.
        token = re.split(r"[/?;&\s]", fragment, maxsplit=1)[0]
    else:
        parsed = urlparse(raw)
        if parsed.scheme in ("http", "https"):
            token = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        else:
            token = raw
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", token):
        raise ValueError(f"Invalid iCloud Shared Album token or URL: {album_ref!r}")
    return token


def _base62_int(text: str) -> int:
    value = 0
    for ch in text:
        idx = BASE62.find(ch)
        if idx < 0:
            raise ValueError(f"Non-base62 character {ch!r}")
        value = value * 62 + idx
    return value


def initial_partition_host(token: str) -> str:
    """Compute Apple's initial Shared Streams partition host from the album token."""
    try:
        if len(token) >= 3:
            first = BASE62.index(token[0])
            part_str = token[1:3] if token[0] == "A" else token[1:2]
            partition = _base62_int(part_str)
            # Apple uses 1-based partition numbers for pNN-sharedstreams.icloud.com
            if first >= 0 and 1 <= partition <= 250:
                return f"p{partition:02d}-sharedstreams.icloud.com"
    except ValueError:
        pass
    return "p01-sharedstreams.icloud.com"


def _is_video_derivative(key: str, meta: dict[str, Any]) -> bool:
    if str(meta.get("mediaAssetType", "")).lower() == "video":
        return True
    key_l = key.lower()
    if key_l in VIDEO_DERIVATIVE_KEYS or key_l.endswith("p") and key_l[:-1].isdigit():
        return True
    mime = str(meta.get("contentType", "")).lower()
    if mime.startswith("video/"):
        return True
    return False


def rank_image_derivatives(photo: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return non-video image derivatives ordered from highest resolution to lowest."""
    derivatives = photo.get("derivatives")
    if not isinstance(derivatives, dict):
        return []
    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    for key, meta in derivatives.items():
        if not isinstance(meta, dict):
            continue
        if _is_video_derivative(str(key), meta):
            continue
        checksum = meta.get("checksum")
        if not checksum:
            continue
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        size = int(meta.get("fileSize") or 0)
        candidates.append((w * h, size, str(key), meta))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [(key, meta) for _, _, key, meta in candidates]


def _ext_from_url_path(url_path: str) -> str:
    clean = url_path.split("?", 1)[0]
    suffix = Path(clean).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}:
        return suffix
    return ".jpg"


def _safe_filename_guid(guid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", guid)


class ICloudSharedAlbumSource:
    """Sync photos from a public iCloud Shared Album (compatible with Apple ADP)."""

    name = "icloud"

    def __init__(
        self,
        album_ref: str,
        db: PhotoDB,
        originals_dir: Path,
        *,
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.token = parse_album_token(album_ref)
        self.db = db
        self.originals_dir = originals_dir
        self._external_client = client
        self.timeout = timeout

    def _get_cached_host(self) -> str:
        hosts = self.db.get_kv("icloud_hosts", {})
        if isinstance(hosts, dict) and hosts.get(self.token):
            return str(hosts[self.token])
        return initial_partition_host(self.token)

    def _set_cached_host(self, host: str) -> None:
        hosts = self.db.get_kv("icloud_hosts", {})
        if not isinstance(hosts, dict):
            hosts = {}
        hosts[self.token] = host
        self.db.set_kv("icloud_hosts", hosts)

    def _post_with_330(
        self, client: httpx.Client, endpoint: str, payload: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        host = self._get_cached_host()
        for _ in range(4):
            url = f"https://{host}/{self.token}/sharedstreams/{endpoint}"
            resp = client.post(url, json=payload, headers=SHAREDSTREAMS_HEADERS)
            if resp.status_code == 330:
                new_host = resp.headers.get("X-Apple-MMe-Host") or resp.headers.get(
                    "x-apple-mme-host"
                )
                if not new_host:
                    try:
                        body = resp.json()
                        new_host = body.get("X-Apple-MMe-Host")
                    except Exception:
                        new_host = None
                if not new_host:
                    raise RuntimeError("Apple 330 response missing X-Apple-MMe-Host")
                host = str(new_host).strip()
                self._set_cached_host(host)
                continue
            resp.raise_for_status()
            return host, resp.json()
        raise RuntimeError("Too many Apple 330 redirects for iCloud Shared Album")

    def _resolve_asset_urls(
        self, client: httpx.Client, host: str, photo_guids: list[str]
    ) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        batch_size = 25
        for start in range(0, len(photo_guids), batch_size):
            chunk = photo_guids[start : start + batch_size]
            _, data = self._post_with_330(
                client, "webasseturls", {"photoGuids": chunk}
            )
            chunk_items = data.get("items") or {}
            if isinstance(chunk_items, dict):
                items.update(chunk_items)
        return items

    def _download_atomic(self, client: httpx.Client, url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        with client.stream("GET", url, follow_redirects=True) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as handle:
                for chunk in resp.iter_bytes():
                    if chunk:
                        handle.write(chunk)
        os.replace(tmp, dest)

    def sync(self) -> SyncResult:
        if not self.token:
            return SyncResult(source=self.name, ok=True, total=0)

        self.originals_dir.mkdir(parents=True, exist_ok=True)
        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=self.timeout)
        try:
            host, stream = self._post_with_330(
                client, "webstream", {"streamCtag": None}
            )
            stream_name = str(stream.get("streamName") or "")
            raw_photos = stream.get("photos") or []

            # Filter out videos, retain photos and Live Photo still derivatives.
            candidates: list[tuple[str, dict[str, Any], list[tuple[str, dict[str, Any]]]]] = []
            seen_guids: set[str] = set()
            for item in raw_photos:
                if not isinstance(item, dict):
                    continue
                if str(item.get("mediaAssetType", "")).lower() == "video":
                    continue
                guid = str(item.get("photoGuid") or "").strip()
                if not guid:
                    continue
                ranked = rank_image_derivatives(item)
                if not ranked:
                    continue
                seen_guids.add(guid)
                candidates.append((guid, item, ranked))

            # Determine which photos need download (incremental webasseturls!).
            existing_map = {
                p.guid: p for p in self.db.list_photos(include_hidden=True, source=self.name)
            }
            need_download: list[tuple[str, dict[str, Any], list[tuple[str, dict[str, Any]]]]] = []
            already_cached: list[tuple[str, dict[str, Any], list[tuple[str, dict[str, Any]]]]] = []
            for entry in candidates:
                guid, item, ranked = entry
                best_checksum = str(ranked[0][1].get("checksum") or "")
                existing = existing_map.get(guid)
                if (
                    existing is not None
                    and existing.checksum == best_checksum
                    and Path(existing.local_path).is_file()
                ):
                    already_cached.append(entry)
                else:
                    need_download.append(entry)

            # Refresh metadata for already cached photos (caption/stream_name may have changed).
            for guid, item, _ranked in already_cached:
                existing = existing_map[guid]
                contributor = " ".join(
                    part
                    for part in (
                        str(item.get("contributorFirstName") or "").strip(),
                        str(item.get("contributorLastName") or "").strip(),
                    )
                    if part
                )
                self.db.upsert_photo(
                    guid=guid,
                    source=self.name,
                    local_path=existing.local_path,
                    checksum=existing.checksum,
                    stream_name=stream_name,
                    caption=str(item.get("caption") or "").strip(),
                    contributor=contributor,
                    date_created=str(item.get("dateCreated") or ""),
                    exif_date=existing.exif_date,
                    width=existing.width,
                    height=existing.height,
                )

            # Resolve download URLs ONLY for new / changed photos.
            added_guids: list[str] = []
            if need_download:
                asset_items = self._resolve_asset_urls(
                    client, host, [guid for guid, _, _ in need_download]
                )
                for guid, item, ranked in need_download:
                    chosen_meta: dict[str, Any] | None = None
                    chosen_url: str | None = None
                    chosen_path_str = ""
                    for _, deriv in ranked:
                        cs = str(deriv.get("checksum") or "")
                        loc_info = asset_items.get(cs)
                        if not isinstance(loc_info, dict):
                            continue
                        url_location = str(loc_info.get("url_location") or "").strip()
                        url_path = str(loc_info.get("url_path") or "").strip()
                        if not url_location or not url_path:
                            continue
                        clean_path = url_path.split("?", 1)[0].lower()
                        if any(clean_path.endswith(ext) for ext in VIDEO_EXTS):
                            continue
                        scheme = "https" if not url_location.startswith("http") else ""
                        chosen_url = (
                            f"{url_location}{url_path}"
                            if not scheme
                            else f"{scheme}://{url_location}{url_path}"
                        )
                        chosen_meta = deriv
                        chosen_path_str = url_path
                        break

                    if not chosen_url or chosen_meta is None:
                        log.warning("No non-video asset URL found for photo %s", guid)
                        continue

                    ext = _ext_from_url_path(chosen_path_str)
                    dest = self.originals_dir / f"{_safe_filename_guid(guid)}{ext}"
                    self._download_atomic(client, chosen_url, dest)

                    meta = extract_image_metadata(dest)
                    width = int(meta["width"] or chosen_meta.get("width") or 0)
                    height = int(meta["height"] or chosen_meta.get("height") or 0)
                    caption = str(item.get("caption") or "").strip() or str(
                        meta["description"] or ""
                    )
                    contributor = " ".join(
                        part
                        for part in (
                            str(item.get("contributorFirstName") or "").strip(),
                            str(item.get("contributorLastName") or "").strip(),
                        )
                        if part
                    )
                    _, is_new = self.db.upsert_photo(
                        guid=guid,
                        source=self.name,
                        local_path=str(dest),
                        checksum=str(chosen_meta.get("checksum") or ""),
                        stream_name=stream_name,
                        caption=caption,
                        contributor=contributor,
                        date_created=str(item.get("dateCreated") or ""),
                        exif_date=str(meta["exif_date"] or ""),
                        width=width,
                        height=height,
                    )
                    if is_new:
                        added_guids.append(guid)

            # Prune originals removed from the Shared Album (unless pinned).
            pruned_guids: list[str] = []
            for guid, existing in existing_map.items():
                if guid in seen_guids or existing.pinned:
                    continue
                self.db.delete_photo(guid)
                local_file = Path(existing.local_path)
                if local_file.is_file():
                    try:
                        local_file.unlink()
                    except OSError:
                        pass
                pruned_guids.append(guid)

            total = len(self.db.list_photos(include_hidden=False, source=self.name))
            return SyncResult(
                source=self.name,
                ok=True,
                total=total,
                added=added_guids,
                pruned=pruned_guids,
                stream_name=stream_name,
            )
        except Exception as exc:
            log.warning("iCloud Shared Album sync failed (keeping cached photos): %s", exc)
            total = len(self.db.list_photos(include_hidden=False, source=self.name))
            return SyncResult(
                source=self.name,
                ok=False,
                total=total,
                error=str(exc),
            )
        finally:
            if owns_client:
                client.close()
