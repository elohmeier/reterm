"""Configuration loading for Home Assistant App and standalone container modes."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

log = logging.getLogger(__name__)

HA_OPTIONS_PATH = Path("/data/options.json")
SECRETS_DIR = Path("/run/secrets")


def _read_secret_file(*names: str) -> str | None:
    for name in names:
        path = SECRETS_DIR / name
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    return None


def _discover_supervisor_mqtt() -> dict[str, Any]:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return {}
    url = os.environ.get("SUPERVISOR_URL", "http://supervisor") + "/services/mqtt"
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(url, headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 200:
                payload = resp.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict):
                    return data
    except Exception as exc:
        log.warning("Supervisor MQTT discovery failed: %s", exc)
    return {}


@dataclass
class AppConfig:
    device_id: str = "reterm-e1004-000000"
    device_model: str = "e1004"  # e1004 | e1001
    orientation: str = "portrait"  # portrait | landscape
    icloud_album: str = ""
    local_dir: str = ""
    framing_mode: str = "smart_crop"  # smart_crop | mat | auto_diptych
    dither_preset: str = "natural"  # natural | vivid | atkinson
    show_captions: bool = True
    timezone: str = "Europe/Berlin"
    schedule_times: list[str] = field(default_factory=lambda: ["06:30"])
    sync_interval_minutes: int = 60
    encoding: str = "auto"  # auto | r6pack | raw
    staging_mode: str = "http"  # http | ssh
    public_base_url: str = ""
    ui_url: str = ""
    ssh_target: str = ""
    ssh_key: str = "/run/secrets/reterm-photos-ssh-key"
    ssh_known_hosts: str = "/config/known_hosts"
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_discovery_prefix: str = "homeassistant"
    ota_enabled: bool = True
    ota_base_url: str = "https://elohmeier.github.io/reterm/flash"
    ota_check_minutes: int = 30
    state_dir: Path = field(default_factory=lambda: Path("/state"))
    profile_path: Path | None = None
    bind_host: str = "0.0.0.0"
    port: int = 8099
    frame_token: str = ""
    enable_background_loops: bool = True

    @property
    def db_path(self) -> Path:
        return self.state_dir / "reterm-photos.db"

    @property
    def originals_dir(self) -> Path:
        return self.state_dir / "originals"

    @property
    def rendered_dir(self) -> Path:
        return self.state_dir / "rendered"

    @property
    def thumbs_dir(self) -> Path:
        return self.state_dir / "thumbs"

    @property
    def uploads_dir(self) -> Path:
        return self.state_dir / "uploads"


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _parse_times(value: Any, default: list[str]) -> list[str]:
    if isinstance(value, list):
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        return cleaned or list(default)
    if isinstance(value, str):
        cleaned = [part.strip() for part in value.split(",") if part.strip()]
        return cleaned or list(default)
    return list(default)


def load_config(
    *,
    options_path: Path | None = None,
    yaml_path: Path | None = None,
    env: dict[str, str] | None = None,
) -> AppConfig:
    """Load config from HA /data/options.json, YAML file, env vars, and /run/secrets."""
    environ = os.environ if env is None else env
    raw: dict[str, Any] = {}

    opt_file = options_path if options_path is not None else HA_OPTIONS_PATH
    if opt_file.is_file():
        log.info("Loading Home Assistant app options from %s", opt_file)
        raw.update(json.loads(opt_file.read_text(encoding="utf-8")))
        if "state_dir" not in raw and not environ.get("RETERM_PHOTOS_STATE_DIR"):
            raw["state_dir"] = "/data/state"

    cfg_file = yaml_path or (
        Path(environ["RETERM_PHOTOS_CONFIG"])
        if environ.get("RETERM_PHOTOS_CONFIG")
        else None
    )
    if cfg_file and cfg_file.is_file():
        loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            raw.update(loaded)

    env_map = {
        "RETERM_PHOTOS_DEVICE_ID": "device_id",
        "RETERM_DEVICE_ID": "device_id",
        "RETERM_PHOTOS_DEVICE_MODEL": "device_model",
        "RETERM_PHOTOS_ORIENTATION": "orientation",
        "RETERM_PHOTOS_ICLOUD_ALBUM": "icloud_album",
        "RETERM_PHOTOS_LOCAL_DIR": "local_dir",
        "RETERM_PHOTOS_FRAMING_MODE": "framing_mode",
        "RETERM_PHOTOS_DITHER_PRESET": "dither_preset",
        "RETERM_PHOTOS_SHOW_CAPTIONS": "show_captions",
        "RETERM_PHOTOS_TIMEZONE": "timezone",
        "RETERM_PHOTOS_SCHEDULE_TIMES": "schedule_times",
        "RETERM_PHOTOS_SYNC_INTERVAL_MINUTES": "sync_interval_minutes",
        "RETERM_PHOTOS_ENCODING": "encoding",
        "RETERM_PHOTOS_STAGING_MODE": "staging_mode",
        "RETERM_PHOTOS_PUBLIC_BASE_URL": "public_base_url",
        "RETERM_PHOTOS_UI_URL": "ui_url",
        "RETERM_PHOTOS_SSH_TARGET": "ssh_target",
        "RETERM_UPLOAD_TARGET": "ssh_target",
        "RETERM_PHOTOS_SSH_KEY": "ssh_key",
        "RETERM_SSH_KEY": "ssh_key",
        "RETERM_PHOTOS_SSH_KNOWN_HOSTS": "ssh_known_hosts",
        "RETERM_KNOWN_HOSTS": "ssh_known_hosts",
        "RETERM_PHOTOS_MQTT_HOST": "mqtt_host",
        "RETERM_MQTT_HOST": "mqtt_host",
        "RETERM_PHOTOS_MQTT_PORT": "mqtt_port",
        "RETERM_MQTT_PORT": "mqtt_port",
        "RETERM_PHOTOS_MQTT_USERNAME": "mqtt_username",
        "RETERM_MQTT_USERNAME": "mqtt_username",
        "RETERM_PHOTOS_MQTT_PASSWORD": "mqtt_password",
        "RETERM_MQTT_PASSWORD": "mqtt_password",
        "RETERM_PHOTOS_MQTT_DISCOVERY_PREFIX": "mqtt_discovery_prefix",
        "RETERM_PHOTOS_OTA_ENABLED": "ota_enabled",
        "RETERM_PHOTOS_OTA_BASE_URL": "ota_base_url",
        "RETERM_PHOTOS_OTA_CHECK_MINUTES": "ota_check_minutes",
        "RETERM_PHOTOS_STATE_DIR": "state_dir",
        "RETERM_STATE_DIR": "state_dir",
        "RETERM_PHOTOS_PROFILE_PATH": "profile_path",
        "RETERM_PHOTOS_BIND_HOST": "bind_host",
        "RETERM_PHOTOS_PORT": "port",
        "RETERM_PHOTOS_FRAME_TOKEN": "frame_token",
    }
    for env_key, field_name in env_map.items():
        if env_key in environ and environ[env_key] != "":
            raw[field_name] = environ[env_key]

    if not raw.get("mqtt_password"):
        secret_pw = _read_secret_file(
            "reterm-photos-mqtt-password", "reterm-mqtt-password"
        )
        if secret_pw:
            raw["mqtt_password"] = secret_pw

    # Supervisor MQTT discovery fallback when running as HA App without explicit mqtt_host.
    if not raw.get("mqtt_host") and environ.get("SUPERVISOR_TOKEN"):
        mqtt_svc = _discover_supervisor_mqtt()
        if mqtt_svc.get("host"):
            raw["mqtt_host"] = str(mqtt_svc["host"])
            if mqtt_svc.get("port"):
                raw["mqtt_port"] = int(mqtt_svc["port"])
            if not raw.get("mqtt_username") and mqtt_svc.get("username"):
                raw["mqtt_username"] = str(mqtt_svc["username"])
            if not raw.get("mqtt_password") and mqtt_svc.get("password"):
                raw["mqtt_password"] = str(mqtt_svc["password"])

    defaults = AppConfig()
    profile_raw = raw.get("profile_path")
    return AppConfig(
        device_id=str(raw.get("device_id") or defaults.device_id),
        device_model=str(raw.get("device_model") or defaults.device_model).lower(),
        orientation=str(raw.get("orientation") or defaults.orientation).lower(),
        icloud_album=str(raw.get("icloud_album") or ""),
        local_dir=str(raw.get("local_dir") or ""),
        framing_mode=str(raw.get("framing_mode") or defaults.framing_mode).lower(),
        dither_preset=str(raw.get("dither_preset") or defaults.dither_preset).lower(),
        show_captions=_parse_bool(raw.get("show_captions"), defaults.show_captions),
        timezone=str(raw.get("timezone") or defaults.timezone),
        schedule_times=_parse_times(raw.get("schedule_times"), defaults.schedule_times),
        sync_interval_minutes=int(
            raw.get("sync_interval_minutes") or defaults.sync_interval_minutes
        ),
        encoding=str(raw.get("encoding") or defaults.encoding).lower(),
        staging_mode=str(raw.get("staging_mode") or defaults.staging_mode).lower(),
        public_base_url=str(raw.get("public_base_url") or "").rstrip("/"),
        ui_url=str(raw.get("ui_url") or "").rstrip("/"),
        ssh_target=str(raw.get("ssh_target") or ""),
        ssh_key=str(raw.get("ssh_key") or defaults.ssh_key),
        ssh_known_hosts=str(raw.get("ssh_known_hosts") or defaults.ssh_known_hosts),
        mqtt_host=str(raw.get("mqtt_host") or ""),
        mqtt_port=int(raw.get("mqtt_port") or defaults.mqtt_port),
        mqtt_username=str(raw.get("mqtt_username") or ""),
        mqtt_password=str(raw.get("mqtt_password") or ""),
        mqtt_discovery_prefix=str(
            raw.get("mqtt_discovery_prefix") or defaults.mqtt_discovery_prefix
        ),
        ota_enabled=_parse_bool(raw.get("ota_enabled"), defaults.ota_enabled),
        ota_base_url=str(raw.get("ota_base_url") or defaults.ota_base_url).rstrip("/"),
        ota_check_minutes=max(
            5, int(raw.get("ota_check_minutes") or defaults.ota_check_minutes)
        ),
        state_dir=Path(raw.get("state_dir") or defaults.state_dir),
        profile_path=Path(profile_raw) if profile_raw else None,
        bind_host=str(raw.get("bind_host") or defaults.bind_host),
        port=int(raw.get("port") or defaults.port),
        frame_token=str(raw.get("frame_token") or ""),
    )
