"""Fleet firmware update manager exposing native Home Assistant MQTT `update` entities.

Watches all reterm frames on the broker (`reterm/+/state`), checks the GitHub Pages
ESP Web Tools manifests (`reterminal-e1001/manifest.json`, `reterminal-e1004/manifest.json`),
and publishes one native HA `update` entity per discovered frame under
`homeassistant/device/reterm-ota-<id>/config` (merged onto the frame's existing HA device).

Clicking "Install" in Home Assistant (or calling `update.install` from an automation)
downloads the CI `firmware.bin`, verifies its ESP32 magic byte and embedded `"fw"` label,
stages it via the configured `FrameStager` (`fw-e1001` / `fw-e1004`), and publishes the
retained `reterm/<id>/ota` message. Once the sleeping frame wakes, flashes, reboots, and
reports the new `fw` version in `reterm/<id>/state`, the retained `ota` topic is cleared
and `in_progress` flips back to `false`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from .db import PhotoDB
from .staging import FrameStager

log = logging.getLogger(__name__)

DEFAULT_OTA_BASE_URL = "https://elohmeier.github.io/reterm/flash"
DEFAULT_REPO_URL = "https://github.com/elohmeier/reterm"
KNOWN_MODELS = ("reterminal-e1001", "reterminal-e1004")
MAX_FIRMWARE_BYTES = 0xC00000  # 12 MiB OTA slot
MIN_FIRMWARE_BYTES = 100_000

_FW_LABEL_RE = re.compile(rb'"fw":"([^"]{1,64})"')
_COMMIT_SUFFIX_RE = re.compile(r"-([0-9a-f]{7,40})$")
_CALVER_SHA_RE = re.compile(r"^(\d{4}\.\d{2}\.\d{2})-([0-9a-f]{7,40})$")


def format_ha_version(version: str) -> str:
    """Format `YYYY.MM.DD-<sha>` as `YYYY.MM.DD (<sha>)` for Home Assistant.

    Home Assistant's `UpdateEntity` uses `AwesomeVersion` to decide whether
    `latest_version` is newer than `installed_version`. For hyphenated git
    SHAs on the same date (`2026.11.29-83ba045` vs `2026.11.29-8899156`),
    AwesomeVersion compares the hex prefix numerically (`83 < 8899156`) and
    wrongly marks a newer commit as older (`state: off`). Formatting as
    `YYYY.MM.DD (<sha>)` puts the string in AwesomeVersion's `UNKNOWN` strategy,
    so HA falls back to exact-match comparison and reliably surfaces every new
    CI commit as an available update.
    """
    raw = version.strip()
    match = _CALVER_SHA_RE.match(raw)
    if match:
        return f"{match.group(1)} ({match.group(2)})"
    return raw


def _safe_id(device_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", device_id)


def short_model_name(model: str) -> str | None:
    m = model.strip().lower()
    if m in ("reterminal-e1001", "e1001"):
        return "e1001"
    if m in ("reterminal-e1004", "e1004"):
        return "e1004"
    return None


def canonical_model_name(model: str) -> str | None:
    short = short_model_name(model)
    return f"reterminal-{short}" if short else None


def device_display_name(frame_id: str, model: str) -> str:
    short = (short_model_name(model) or "e1004").upper()
    suffix = frame_id[-6:] if len(frame_id) >= 6 else frame_id
    return f"reTerminal {short} {suffix}"


def extract_firmware_version(firmware_bytes: bytes) -> str | None:
    """Extract the embedded `RETERM_FW_VERSION` JSON literal from a firmware binary."""
    match = _FW_LABEL_RE.search(firmware_bytes)
    if not match:
        return None
    return match.group(1).decode("ascii", errors="replace")


def release_url_for_version(version: str, repo_url: str = DEFAULT_REPO_URL) -> str:
    base = repo_url.rstrip("/")
    match = _COMMIT_SUFFIX_RE.search(version.strip())
    if match:
        return f"{base}/commit/{match.group(1)}"
    return f"{base}/commits/main"


def build_ha_update_discovery(
    frame_id: str,
    model: str,
    *,
    discovery_prefix: str = "homeassistant",
) -> tuple[str, dict[str, Any]]:
    """Build device-based HA MQTT `update` discovery payload merged onto the frame's device."""
    safe = _safe_id(frame_id)
    topic = f"{discovery_prefix}/device/reterm-ota-{safe}/config"
    payload = {
        "device": {
            "identifiers": [frame_id],
            "name": device_display_name(frame_id, model),
            "manufacturer": "Seeed Studio",
            "model": canonical_model_name(model) or model,
        },
        "origin": {
            "name": "reterm-photos",
            "url": DEFAULT_REPO_URL,
        },
        "components": {
            "firmware": {
                "platform": "update",
                "unique_id": f"reterm_ota_{safe}_firmware",
                "name": "Firmware",
                "device_class": "firmware",
                "entity_category": "config",
                "state_topic": f"reterm/{frame_id}/ota/state",
                "command_topic": f"reterm/{frame_id}/ota/install",
                "payload_install": "INSTALL",
            }
        },
    }
    return topic, payload


class FleetOtaManager:
    """Tracks discovered reterm frames, polls CI manifests, and executes HA-triggered OTAs."""

    def __init__(
        self,
        *,
        db: PhotoDB,
        stager: FrameStager,
        publish_fn: Callable[[str, bytes | str, bool], bool],
        discovery_prefix: str = "homeassistant",
        ota_base_url: str = DEFAULT_OTA_BASE_URL,
        repo_url: str = DEFAULT_REPO_URL,
        enabled: bool = True,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.db = db
        self.stager = stager
        self._publish = publish_fn
        self.discovery_prefix = discovery_prefix
        self.ota_base_url = ota_base_url.rstrip("/")
        self.repo_url = repo_url.rstrip("/")
        self.enabled = enabled
        self._external_client = http_client
        self._lock = threading.RLock()
        self._discovered_published: set[str] = set()

    def _load_frames(self) -> dict[str, dict[str, Any]]:
        data = self.db.get_kv("fleet_frames")
        return dict(data) if isinstance(data, dict) else {}

    def _save_frames(self, frames: dict[str, dict[str, Any]]) -> None:
        self.db.set_kv("fleet_frames", frames)

    def _load_manifests(self) -> dict[str, dict[str, Any]]:
        data = self.db.get_kv("ota_manifests")
        return dict(data) if isinstance(data, dict) else {}

    def _save_manifests(self, manifests: dict[str, dict[str, Any]]) -> None:
        self.db.set_kv("ota_manifests", manifests)

    def _load_pending(self) -> dict[str, dict[str, Any]]:
        data = self.db.get_kv("ota_pending")
        return dict(data) if isinstance(data, dict) else {}

    def _save_pending(self, pending: dict[str, dict[str, Any]]) -> None:
        self.db.set_kv("ota_pending", pending)

    def on_mqtt_connected(self) -> None:
        """Republish discovery and state for all known frames after a broker reconnect."""
        if not self.enabled:
            return
        with self._lock:
            self._discovered_published.clear()
            frames = self._load_frames()
            manifests = self._load_manifests()
            pending = self._load_pending()
            for frame_id, info in frames.items():
                model = info.get("model") or ""
                if canonical_model_name(model):
                    self._publish_discovery_for(frame_id, model)
                    self._publish_update_state(frame_id, info, manifests, pending)

    def _publish_discovery_for(self, frame_id: str, model: str) -> None:
        topic, payload = build_ha_update_discovery(
            frame_id, model, discovery_prefix=self.discovery_prefix
        )
        self._publish(topic, json.dumps(payload), True)
        self._discovered_published.add(frame_id)

    def _publish_update_state(
        self,
        frame_id: str,
        info: dict[str, Any],
        manifests: dict[str, dict[str, Any]],
        pending: dict[str, dict[str, Any]],
    ) -> None:
        model = canonical_model_name(str(info.get("model") or ""))
        if not model:
            return
        installed = str(info.get("fw") or "").strip()
        if not installed:
            return
        manifest = manifests.get(model) or {}
        latest = str(manifest.get("version") or installed)
        pend = pending.get(frame_id)
        in_progress = bool(pend and pend.get("version") and pend.get("version") != installed)

        summary_parts: list[str] = []
        if in_progress:
            summary_parts.append(
                f"Queued {pend['version']} — installs automatically on the frame's next wake."
            )
        elif info.get("last_ota_error"):
            summary_parts.append(f"Last OTA error: {info['last_ota_error']}")
        elif installed != latest:
            summary_parts.append(
                "Click Install to stage and queue OTA for the frame's next check-in."
            )
        else:
            summary_parts.append("Up to date.")

        state_payload = {
            "installed_version": format_ha_version(installed),
            "latest_version": format_ha_version(latest),
            "title": f"reterm {model}",
            "in_progress": in_progress,
            "release_summary": " ".join(summary_parts)[:255],
            "release_url": release_url_for_version(latest, self.repo_url),
        }
        self._publish(f"reterm/{frame_id}/ota/state", json.dumps(state_payload), True)

    def handle_frame_state(self, frame_id: str, state: dict[str, Any]) -> None:
        """Record any frame checking in on `reterm/<id>/state` and confirm completed OTAs."""
        if not self.enabled:
            return
        model = canonical_model_name(str(state.get("model") or ""))
        fw = str(state.get("fw") or "").strip()
        if not model or not fw:
            return

        with self._lock:
            frames = self._load_frames()
            manifests = self._load_manifests()
            pending = self._load_pending()

            prev = frames.get(frame_id, {})
            info = {
                "model": model,
                "fw": fw,
                "battery_pct": state.get("battery_pct"),
                "next_wake": state.get("next_wake"),
                "last_seen": time.time(),
                "last_ota_error": prev.get("last_ota_error", ""),
            }

            # If a queued OTA has now been confirmed by the frame booting into it,
            # clear the retained `reterm/<id>/ota` topic and mark complete.
            pend = pending.get(frame_id)
            if pend and pend.get("version") == fw:
                log.info("Fleet OTA confirmed: %s now runs %s", frame_id, fw)
                self._publish(f"reterm/{frame_id}/ota", "", True)
                pending.pop(frame_id, None)
                self._save_pending(pending)
                info["last_ota_error"] = ""

            frames[frame_id] = info
            self._save_frames(frames)

            if frame_id not in self._discovered_published:
                self._publish_discovery_for(frame_id, model)
            self._publish_update_state(frame_id, info, manifests, pending)

    def handle_retained_ota(self, frame_id: str, payload: bytes) -> None:
        """Mirror externally-queued (e.g. CLI) retained `reterm/<id>/ota` into HA in_progress."""
        if not self.enabled:
            return
        with self._lock:
            frames = self._load_frames()
            manifests = self._load_manifests()
            pending = self._load_pending()

            text = payload.decode("utf-8", errors="replace").strip()
            if not text:
                if frame_id in pending:
                    pending.pop(frame_id, None)
                    self._save_pending(pending)
                    if frame_id in frames:
                        self._publish_update_state(frame_id, frames[frame_id], manifests, pending)
                return

            try:
                data = json.loads(text)
            except Exception:
                return
            version = str(data.get("version") or "").strip()
            if not version:
                return
            # Ignore if frame already runs it.
            if frame_id in frames and frames[frame_id].get("fw") == version:
                return
            pending[frame_id] = {
                "version": version,
                "id": str(data.get("id") or ""),
                "sha256": str(data.get("sha256") or ""),
                "queued_at": time.time(),
            }
            self._save_pending(pending)
            if frame_id in frames:
                self._publish_update_state(frame_id, frames[frame_id], manifests, pending)

    def handle_frame_event(self, frame_id: str, event: dict[str, Any]) -> None:
        """Clear `in_progress` and record detail if a frame reports an OTA failure."""
        if not self.enabled or event.get("event") != "ota":
            return
        if event.get("ok") is not False:
            return
        detail = str(event.get("detail") or "unknown OTA error")
        log.warning("Fleet OTA failed on %s: %s", frame_id, detail)
        with self._lock:
            frames = self._load_frames()
            manifests = self._load_manifests()
            pending = self._load_pending()
            pending.pop(frame_id, None)
            self._save_pending(pending)
            if frame_id in frames:
                frames[frame_id]["last_ota_error"] = detail
                self._save_frames(frames)
                self._publish_update_state(frame_id, frames[frame_id], manifests, pending)

    def check_releases(self) -> dict[str, dict[str, Any]]:
        """Poll GitHub Pages `manifest.json` for all known models and update HA entities."""
        if not self.enabled:
            return {}
        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=20.0, follow_redirects=True)
        try:
            manifests = self._load_manifests()
            changed = False
            for model in KNOWN_MODELS:
                url = f"{self.ota_base_url}/{model}/manifest.json"
                headers: dict[str, str] = {}
                prev = manifests.get(model) or {}
                if prev.get("etag"):
                    headers["If-None-Match"] = str(prev["etag"])
                try:
                    resp = client.get(url, headers=headers)
                    if resp.status_code == 304:
                        prev["checked_at"] = time.time()
                        manifests[model] = prev
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    version = str(data.get("version") or "").strip()
                    if not version:
                        continue
                    if prev.get("version") != version:
                        log.info("New CI firmware available for %s: %s", model, version)
                        changed = True
                    manifests[model] = {
                        "version": version,
                        "etag": resp.headers.get("etag", ""),
                        "manifest_url": url,
                        "firmware_url": f"{self.ota_base_url}/{model}/firmware.bin",
                        "checked_at": time.time(),
                    }
                except Exception as exc:
                    log.warning("Firmware manifest check failed for %s: %s", model, exc)

            with self._lock:
                self._save_manifests(manifests)
                frames = self._load_frames()
                pending = self._load_pending()
                for frame_id, info in frames.items():
                    if frame_id not in self._discovered_published:
                        self._publish_discovery_for(frame_id, str(info.get("model") or ""))
                    self._publish_update_state(frame_id, info, manifests, pending)
                if changed:
                    log.info("Updated HA firmware entities for %d frame(s)", len(frames))
            return manifests
        finally:
            if owns_client:
                client.close()

    def install_update(self, frame_id: str) -> dict[str, Any]:
        """Download CI `firmware.bin`, verify magic & version, stage it, and queue MQTT OTA."""
        if not self.enabled:
            raise RuntimeError("Fleet OTA manager is disabled")

        with self._lock:
            frames = self._load_frames()
            info = frames.get(frame_id)
            if not info:
                raise KeyError(f"Unknown reterm frame: {frame_id}")
            model = canonical_model_name(str(info.get("model") or ""))
            short = short_model_name(model or "")
            if not model or not short:
                raise ValueError(f"Unsupported frame model for {frame_id}: {info.get('model')!r}")

        manifests = self.check_releases()
        manifest = manifests.get(model)
        if not manifest or not manifest.get("version"):
            raise RuntimeError(f"No CI firmware manifest available for {model}")

        version = str(manifest["version"])
        fw_url = str(manifest.get("firmware_url") or f"{self.ota_base_url}/{model}/firmware.bin")

        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=60.0, follow_redirects=True)
        try:
            resp = client.get(fw_url)
            resp.raise_for_status()
            fw_bytes = resp.content
        finally:
            if owns_client:
                client.close()

        if len(fw_bytes) < MIN_FIRMWARE_BYTES or len(fw_bytes) > MAX_FIRMWARE_BYTES:
            raise RuntimeError(f"Unexpected firmware size: {len(fw_bytes)} bytes")
        if fw_bytes[0] != 0xE9:
            raise RuntimeError("Downloaded file is not a valid ESP32 firmware image (bad magic)")

        embedded = extract_firmware_version(fw_bytes)
        if embedded != version:
            raise RuntimeError(
                f"Firmware version mismatch: manifest says {version!r}, binary contains {embedded!r}"
            )

        sha256 = hashlib.sha256(fw_bytes).hexdigest()
        page_name = f"fw-{short}"
        staged_url = self.stager.stage(page_name, fw_bytes)

        now_ts = int(time.time())
        ota_id = f"ota-{version}-{now_ts}"
        ota_payload = {
            "id": ota_id,
            "url": staged_url,
            "sha256": sha256,
            "version": version,
        }

        with self._lock:
            self._publish(f"reterm/{frame_id}/ota", json.dumps(ota_payload), True)
            frames = self._load_frames()
            pending = self._load_pending()
            pending[frame_id] = {
                "version": version,
                "id": ota_id,
                "sha256": sha256,
                "url": staged_url,
                "queued_at": time.time(),
            }
            self._save_pending(pending)
            if frame_id in frames:
                frames[frame_id]["last_ota_error"] = ""
                self._save_frames(frames)
                self._publish_update_state(frame_id, frames[frame_id], manifests, pending)

        log.info(
            "Queued fleet OTA for %s (%s): %s sha256=%s -> %s",
            frame_id,
            model,
            version,
            sha256[:12],
            staged_url,
        )
        return ota_payload

    def handle_install_command(self, frame_id: str, value: str) -> None:
        """Handle HA MQTT `update.install` button press (`INSTALL`)."""
        if not self.enabled:
            return
        if value.strip().upper() not in ("INSTALL", "PRESS", "1", "TRUE", ""):
            return

        def _worker() -> None:
            try:
                self.install_update(frame_id)
            except Exception as exc:
                log.error("HA-triggered OTA install failed for %s: %s", frame_id, exc)
                with self._lock:
                    frames = self._load_frames()
                    manifests = self._load_manifests()
                    pending = self._load_pending()
                    if frame_id in frames:
                        frames[frame_id]["last_ota_error"] = str(exc)
                        self._save_frames(frames)
                        self._publish_update_state(frame_id, frames[frame_id], manifests, pending)

        threading.Thread(target=_worker, name=f"ota-{frame_id}", daemon=True).start()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            frames = self._load_frames()
            manifests = self._load_manifests()
            pending = self._load_pending()
            out_frames: dict[str, Any] = {}
            for frame_id, info in sorted(frames.items()):
                model = str(info.get("model") or "")
                latest = str((manifests.get(model) or {}).get("version") or "")
                installed = str(info.get("fw") or "")
                pend = pending.get(frame_id)
                out_frames[frame_id] = {
                    **info,
                    "latest_version": latest,
                    "update_available": bool(latest and installed and installed != latest),
                    "in_progress": bool(pend and pend.get("version") != installed),
                    "pending": pend,
                }
            return {
                "enabled": self.enabled,
                "ota_base_url": self.ota_base_url,
                "manifests": manifests,
                "frames": out_frames,
            }
