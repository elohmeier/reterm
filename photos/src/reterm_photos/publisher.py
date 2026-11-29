"""MQTT publisher, HA Discovery definitions, capability negotiation, and control subscriber."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)


def _safe_id(device_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", device_id)


def resolve_encoding(
    configured: str,
    model: str,
    frame_state: dict[str, Any] | None = None,
) -> str:
    """Negotiate wire encoding ('r6pack' vs 'raw') from config and frame capabilities."""
    if model.lower() == "e1001":
        return "raw"
    cfg = (configured or "auto").lower()
    if cfg in ("raw", "r6pack"):
        return cfg
    if isinstance(frame_state, dict):
        encodings = frame_state.get("encodings")
        if isinstance(encodings, list) and "r6pack" in encodings:
            return "r6pack"
    return "raw"


def build_pages_command(
    pages: list[dict[str, str]],
    *,
    encoding: str = "raw",
    issued: int | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Build retained reterm/<device_id>/cmd payload for the rolling page window."""
    if not pages:
        raise ValueError("build_pages_command requires at least one page")
    ts = int(time.time()) if now_ts is None else int(now_ts)
    issued_ts = ts if issued is None else int(issued)
    home_sha = pages[0]["sha256"]
    formatted_pages: list[dict[str, str]] = []
    for page in pages:
        entry: dict[str, str] = {
            "name": page["name"],
            "title": page["title"],
            "url": page["url"],
            "sha256": page["sha256"],
        }
        if encoding == "r6pack":
            entry["encoding"] = "r6pack"
        formatted_pages.append(entry)
    return {
        "action": "pages",
        "id": f"photos-{home_sha[:12]}-{ts}",
        "issued": issued_ts,
        "pages": formatted_pages,
    }


def build_ha_discovery_messages(
    device_id: str,
    *,
    discovery_prefix: str = "homeassistant",
    configuration_url: str = "",
) -> list[tuple[str, dict[str, Any]]]:
    """Return retained HA device-based MQTT discovery (topic, payload) pairs.

    Uses ``homeassistant/device/<id>/config`` and ``reterm/<device_id>/photos/...``
    so it shares the exact broker ACL as the reterm firmware itself.
    """
    safe = _safe_id(device_id)
    base = f"reterm/{device_id}/photos"
    state_topic = f"{base}/state"
    device: dict[str, Any] = {
        "identifiers": [f"reterm_photos_{safe}"],
        "name": f"reterm Photos ({device_id})",
        "manufacturer": "reterm",
        "model": "reterm-photos Companion",
        "via_device": device_id,
    }
    if configuration_url:
        device["configuration_url"] = configuration_url

    components: dict[str, dict[str, Any]] = {}

    def add(key: str, platform: str, config: dict[str, Any]) -> None:
        uid = f"reterm_photos_{safe}_{key}"
        components[key] = {"platform": platform, "unique_id": uid, **config}

    # Sensors
    add(
        "current_photo",
        "sensor",
        {
            "name": "Current photo",
            "state_topic": state_topic,
            "value_template": "{{ value_json.current_photo }}",
            "icon": "mdi:image",
        },
    )
    add(
        "album_count",
        "sensor",
        {
            "name": "Album photo count",
            "state_topic": state_topic,
            "value_template": "{{ value_json.album_count }}",
            "state_class": "measurement",
            "icon": "mdi:image-multiple",
        },
    )
    add(
        "last_sync",
        "sensor",
        {
            "name": "Last sync",
            "state_topic": state_topic,
            "value_template": "{{ value_json.last_sync }}",
            "device_class": "timestamp",
            "icon": "mdi:cloud-sync",
        },
    )
    add(
        "sync_status",
        "sensor",
        {
            "name": "Sync status",
            "state_topic": state_topic,
            "value_template": "{{ value_json.sync_status }}",
            "icon": "mdi:check-network-outline",
        },
    )

    # Buttons
    for key, label, icon in (
        ("next", "Next photo", "mdi:skip-next"),
        ("prev", "Previous photo", "mdi:skip-previous"),
        ("sync", "Sync album now", "mdi:sync"),
        ("hide_current", "Hide current photo", "mdi:eye-off"),
    ):
        add(
            key,
            "button",
            {
                "name": label,
                "command_topic": f"{base}/cmd/{key}",
                "payload_press": "PRESS",
                "icon": icon,
            },
        )

    # Pause rotation switch
    add(
        "pause",
        "switch",
        {
            "name": "Pause rotation",
            "state_topic": state_topic,
            "value_template": "{{ 'ON' if value_json.paused else 'OFF' }}",
            "command_topic": f"{base}/cmd/pause/set",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:pause-circle-outline",
        },
    )

    # Selects
    for key, label, options, icon in (
        (
            "framing_mode",
            "Framing mode",
            ["smart_crop", "mat", "auto_diptych"],
            "mdi:crop",
        ),
        (
            "dither_preset",
            "Dither preset",
            ["natural", "vivid", "film", "grain", "atkinson"],
            "mdi:palette",
        ),
        (
            "orientation",
            "Orientation",
            ["portrait", "landscape"],
            "mdi:phone-rotate-landscape",
        ),
    ):
        add(
            key,
            "select",
            {
                "name": label,
                "state_topic": state_topic,
                "value_template": f"{{{{ value_json.{key} }}}}",
                "command_topic": f"{base}/cmd/{key}/set",
                "options": options,
                "icon": icon,
            },
        )

    # MQTT Image entity (live JPEG preview pushed over MQTT)
    add(
        "preview",
        "image",
        {
            "name": "Current photo preview",
            "image_topic": f"{base}/preview.jpg",
            "content_type": "image/jpeg",
            "icon": "mdi:image-frame",
        },
    )

    topic = f"{discovery_prefix}/device/reterm-photos-{safe}/config"
    payload = {
        "device": device,
        "origin": {
            "name": "reterm-photos",
            "url": "https://github.com/elohmeier/reterm",
        },
        "components": components,
    }
    return [(topic, payload)]


class MqttPublisher:
    """Persistent MQTT connection for frame state, HA discovery, commands, and schedules."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        device_id: str,
        discovery_prefix: str = "homeassistant",
        configuration_url: str = "",
        on_frame_state: Callable[[dict[str, Any]], None] | None = None,
        on_control_command: Callable[[str, str], None] | None = None,
        on_fleet_state: Callable[[str, dict[str, Any]], None] | None = None,
        on_fleet_ota: Callable[[str, bytes], None] | None = None,
        on_fleet_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_fleet_install: Callable[[str, str], None] | None = None,
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.device_id = device_id
        self.discovery_prefix = discovery_prefix
        self.configuration_url = configuration_url
        self._on_frame_state = on_frame_state
        self._on_control_command = on_control_command
        self._on_fleet_state = on_fleet_state
        self._on_fleet_ota = on_fleet_ota
        self._on_fleet_event = on_fleet_event
        self._on_fleet_install = on_fleet_install
        self._on_connected = on_connected
        self._client: mqtt.Client | None = None
        self._connected = threading.Event()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.host)

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def start(self) -> None:
        if not self.enabled:
            log.info("MQTT host not configured; running without MQTT broker")
            return

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"reterm-photos-{_safe_id(self.device_id)}",
        )
        if self.username:
            client.username_pw_set(self.username, self.password or None)

        def on_connect(cli, userdata, flags, reason_code, properties=None):
            if reason_code == 0:
                log.info("Connected to MQTT broker %s:%s", self.host, self.port)
                self._connected.set()
                cli.subscribe(f"reterm/{self.device_id}/state", qos=1)
                cli.subscribe(f"reterm/{self.device_id}/photos/cmd/#", qos=1)
                if (
                    self._on_fleet_state
                    or self._on_fleet_ota
                    or self._on_fleet_event
                    or self._on_fleet_install
                ):
                    cli.subscribe("reterm/+/state", qos=1)
                    cli.subscribe("reterm/+/ota", qos=1)
                    cli.subscribe("reterm/+/event", qos=1)
                    cli.subscribe("reterm/+/ota/install", qos=1)
                self.publish_discovery()
                if self._on_connected:
                    self._on_connected()
            else:
                log.warning("MQTT connect returned reason_code=%s", reason_code)

        def on_disconnect(cli, userdata, disconnect_flags, reason_code, properties=None):
            self._connected.clear()
            log.info("Disconnected from MQTT broker (%s)", reason_code)

        def on_message(cli, userdata, msg):
            self.handle_message(msg.topic, msg.payload)

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        self._client = client
        try:
            client.connect_async(self.host, self.port, keepalive=60)
            client.loop_start()
        except Exception as exc:
            log.warning("Failed to initiate MQTT connection: %s", exc)

    def stop(self) -> None:
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self._connected.clear()

    def handle_message(self, topic: str, payload: bytes) -> None:
        """Process incoming MQTT messages (directly callable in unit tests)."""
        state_topic = f"reterm/{self.device_id}/state"
        cmd_prefix = f"reterm/{self.device_id}/photos/cmd/"

        if topic == state_topic:
            try:
                data = json.loads(payload.decode("utf-8"))
                if isinstance(data, dict):
                    if self._on_frame_state:
                        self._on_frame_state(data)
                    if self._on_fleet_state:
                        self._on_fleet_state(self.device_id, data)
            except Exception as exc:
                log.warning("Malformed frame state on %s: %s", topic, exc)
            return

        if topic.startswith(cmd_prefix):
            action = topic.removeprefix(cmd_prefix)
            value = payload.decode("utf-8", errors="replace").strip()
            if self._on_control_command:
                try:
                    self._on_control_command(action, value)
                except Exception as exc:
                    log.warning("Control command %s=%r failed: %s", action, value, exc)
            return

        parts = topic.split("/")
        if len(parts) == 3 and parts[0] == "reterm":
            _, frame_id, leaf = parts
            if leaf == "state" and self._on_fleet_state:
                try:
                    data = json.loads(payload.decode("utf-8"))
                    if isinstance(data, dict):
                        self._on_fleet_state(frame_id, data)
                except Exception as exc:
                    log.warning("Malformed fleet state on %s: %s", topic, exc)
            elif leaf == "ota" and self._on_fleet_ota:
                self._on_fleet_ota(frame_id, payload)
            elif leaf == "event" and self._on_fleet_event:
                try:
                    data = json.loads(payload.decode("utf-8"))
                    if isinstance(data, dict):
                        self._on_fleet_event(frame_id, data)
                except Exception:
                    pass
        elif len(parts) == 4 and parts[0] == "reterm" and parts[2] == "ota" and parts[3] == "install":
            if self._on_fleet_install:
                value = payload.decode("utf-8", errors="replace").strip()
                self._on_fleet_install(parts[1], value)

    def _publish(
        self, topic: str, payload: bytes | str, *, retain: bool = True, qos: int = 1
    ) -> bool:
        with self._lock:
            if self._client is None:
                return False
            try:
                info = self._client.publish(topic, payload, qos=qos, retain=retain)
                on_paho_thread = threading.current_thread() is getattr(
                    self._client, "_thread", None
                )
                if self._connected.is_set() and not on_paho_thread:
                    info.wait_for_publish(timeout=5.0)
                return True
            except Exception as exc:
                log.warning("MQTT publish to %s failed: %s", topic, exc)
                return False

    def publish_raw(self, topic: str, payload: bytes | str, retain: bool = True) -> bool:
        return self._publish(topic, payload, retain=retain, qos=1)

    def publish_discovery(self) -> None:
        for topic, payload in build_ha_discovery_messages(
            self.device_id,
            discovery_prefix=self.discovery_prefix,
            configuration_url=self.configuration_url,
        ):
            self._publish(topic, json.dumps(payload), retain=True, qos=1)

    def publish_pages_command(self, command: dict[str, Any]) -> bool:
        return self._publish(
            f"reterm/{self.device_id}/cmd", json.dumps(command), retain=True, qos=1
        )

    def publish_schedule(self, schedule: dict[str, Any]) -> bool:
        return self._publish(
            f"reterm/{self.device_id}/schedule", json.dumps(schedule), retain=True, qos=1
        )

    def publish_companion_state(self, state: dict[str, Any]) -> bool:
        return self._publish(
            f"reterm/{self.device_id}/photos/state",
            json.dumps(state),
            retain=True,
            qos=1,
        )

    def publish_preview_jpeg(self, jpeg_bytes: bytes) -> bool:
        return self._publish(
            f"reterm/{self.device_id}/photos/preview.jpg",
            jpeg_bytes,
            retain=True,
            qos=1,
        )
