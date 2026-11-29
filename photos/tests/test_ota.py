"""Tests for FleetOtaManager and native Home Assistant MQTT `update` integration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from reterm_photos.db import PhotoDB
from reterm_photos.ota import (
    FleetOtaManager,
    build_ha_update_discovery,
    extract_firmware_version,
    format_ha_version,
    release_url_for_version,
)
from reterm_photos.staging import HttpStager


def _make_fake_firmware(version: str, size: int = 120_000) -> bytes:
    header = b"\xe9\x04\x02\x20" + f'{{"fw":"{version}"}}'.encode("ascii")
    return header + b"\x00" * (size - len(header))


def test_discovery_payload_and_helpers():
    topic, payload = build_ha_update_discovery("reterm-e1004-a172e0", "reterminal-e1004")
    assert topic == "homeassistant/device/reterm-ota-reterm-e1004-a172e0/config"
    assert payload["device"]["identifiers"] == ["reterm-e1004-a172e0"]
    assert payload["device"]["name"] == "reTerminal E1004 a172e0"
    comp = payload["components"]["firmware"]
    assert comp["platform"] == "update"
    assert comp["device_class"] == "firmware"
    assert comp["state_topic"] == "reterm/reterm-e1004-a172e0/ota/state"
    assert comp["command_topic"] == "reterm/reterm-e1004-a172e0/ota/install"
    assert comp["payload_install"] == "INSTALL"

    fw = _make_fake_firmware("2026.11.29-83ba045")
    assert extract_firmware_version(fw) == "2026.11.29-83ba045"
    assert (
        release_url_for_version("2026.11.29-83ba045")
        == "https://github.com/elohmeier/reterm/commit/83ba045"
    )
    assert format_ha_version("2026.11.29-83ba045") == "2026.11.29 (83ba045)"
    assert format_ha_version("dev") == "dev"


def test_fleet_ota_lifecycle_discover_install_confirm(tmp_path: Path):
    db = PhotoDB(tmp_path / "ota.db")
    stager = HttpStager(tmp_path / "rendered", "http://192.168.20.5:8099", "tok123")
    published: dict[str, bytes | str] = {}

    def fake_pub(topic: str, payload: bytes | str, retain: bool) -> bool:
        published[topic] = payload
        return True

    fw_e1004 = _make_fake_firmware("2026.11.29-83ba045")
    fw_e1001 = _make_fake_firmware("2026.11.29-83ba045")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/reterminal-e1004/manifest.json"):
            if request.headers.get("if-none-match") == '"etag-e1004"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                json={"version": "2026.11.29-83ba045"},
                headers={"ETag": '"etag-e1004"'},
            )
        if path.endswith("/reterminal-e1001/manifest.json"):
            return httpx.Response(200, json={"version": "2026.11.29-83ba045"})
        if path.endswith("/reterminal-e1004/firmware.bin"):
            return httpx.Response(200, content=fw_e1004)
        if path.endswith("/reterminal-e1001/firmware.bin"):
            return httpx.Response(200, content=fw_e1001)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    mgr = FleetOtaManager(
        db=db,
        stager=stager,
        publish_fn=fake_pub,
        ota_base_url="https://example.test/flash",
        http_client=client,
    )

    # 1. Frame checks in on older firmware -> HA update discovery + state published.
    mgr.handle_frame_state(
        "reterm-e1004-a172e0",
        {"model": "reterminal-e1004", "fw": "2026.11.29-8899156", "battery_pct": 80},
    )
    assert "homeassistant/device/reterm-ota-reterm-e1004-a172e0/config" in published

    # 2. Poll CI manifests -> update becomes available in HA.
    mgr.check_releases()
    state1 = json.loads(str(published["reterm/reterm-e1004-a172e0/ota/state"]))
    assert state1["installed_version"] == "2026.11.29 (8899156)"
    assert state1["latest_version"] == "2026.11.29 (83ba045)"
    assert state1["in_progress"] is False

    # 3. User clicks Install in HA -> stages firmware & publishes retained reterm/<id>/ota.
    ota_cmd = mgr.install_update("reterm-e1004-a172e0")
    assert ota_cmd["version"] == "2026.11.29-83ba045"
    assert ota_cmd["sha256"] == hashlib.sha256(fw_e1004).hexdigest()
    assert ota_cmd["url"] == "http://192.168.20.5:8099/frames/tok123/fw-e1004.bin"
    assert (tmp_path / "rendered" / "fw-e1004.bin").read_bytes() == fw_e1004

    state2 = json.loads(str(published["reterm/reterm-e1004-a172e0/ota/state"]))
    assert state2["in_progress"] is True
    assert json.loads(str(published["reterm/reterm-e1004-a172e0/ota"]))["sha256"] == ota_cmd["sha256"]

    # 4. Frame wakes, flashes, reboots, and reports the new fw -> retained ota cleared, done!
    mgr.handle_frame_state(
        "reterm-e1004-a172e0",
        {"model": "reterminal-e1004", "fw": "2026.11.29-83ba045", "battery_pct": 79},
    )
    assert published["reterm/reterm-e1004-a172e0/ota"] == ""
    state3 = json.loads(str(published["reterm/reterm-e1004-a172e0/ota/state"]))
    assert state3["installed_version"] == "2026.11.29 (83ba045)"
    assert state3["latest_version"] == "2026.11.29 (83ba045)"
    assert state3["in_progress"] is False
    db.close()


def test_fleet_ota_rejects_mismatched_version_and_handles_failure_event(tmp_path: Path):
    db = PhotoDB(tmp_path / "ota-err.db")
    stager = HttpStager(tmp_path / "rendered", "http://192.168.20.5:8099", "tok123")
    published: dict[str, bytes | str] = {}

    def fake_pub(topic: str, payload: bytes | str, retain: bool) -> bool:
        published[topic] = payload
        return True

    bad_fw = _make_fake_firmware("2026.11.28-wrong")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("manifest.json"):
            return httpx.Response(200, json={"version": "2026.11.29-83ba045"})
        return httpx.Response(200, content=bad_fw)

    mgr = FleetOtaManager(
        db=db,
        stager=stager,
        publish_fn=fake_pub,
        ota_base_url="https://example.test/flash",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    mgr.handle_frame_state(
        "reterm-e1001-d9b4dc",
        {"model": "reterminal-e1001", "fw": "2026.11.29-8899156"},
    )
    with pytest.raises(RuntimeError, match="version mismatch"):
        mgr.install_update("reterm-e1001-d9b4dc")

    # Externally queued OTA + failure event clears in_progress and surfaces error.
    mgr.handle_retained_ota(
        "reterm-e1001-d9b4dc",
        json.dumps({"id": "ota-1", "version": "2026.11.29-83ba045"}).encode(),
    )
    assert json.loads(str(published["reterm/reterm-e1001-d9b4dc/ota/state"]))["in_progress"] is True

    mgr.handle_frame_event(
        "reterm-e1001-d9b4dc",
        {"event": "ota", "ok": False, "detail": "sha256 mismatch"},
    )
    st = json.loads(str(published["reterm/reterm-e1001-d9b4dc/ota/state"]))
    assert st["in_progress"] is False
    assert "sha256 mismatch" in st["release_summary"]
    db.close()
