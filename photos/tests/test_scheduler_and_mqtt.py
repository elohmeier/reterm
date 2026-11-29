"""Tests for rotation deck, capability negotiation, MQTT discovery/payloads, staging, and FastAPI."""

from __future__ import annotations

import json
import random
import re
from datetime import UTC, datetime
from pathlib import Path

from conftest import make_jpeg_bytes
from fastapi.testclient import TestClient

from reterm_photos.config import AppConfig, load_config
from reterm_photos.db import PhotoDB
from reterm_photos.publisher import (
    build_ha_discovery_messages,
    build_pages_command,
    resolve_encoding,
)
from reterm_photos.scheduler import RotationDeck, build_schedule_payload
from reterm_photos.service import PhotoFrameService
from reterm_photos.staging import SshStager
from reterm_photos.web.app import create_app


class RecordingPublisher:
    """In-memory stand-in for MqttPublisher to capture all published MQTT messages."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.connected = True
        self.commands: list[dict] = []
        self.schedules: list[dict] = []
        self.states: list[dict] = []
        self.previews: list[bytes] = []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def publish_pages_command(self, command: dict) -> bool:
        self.commands.append(command)
        return True

    def publish_schedule(self, schedule: dict) -> bool:
        self.schedules.append(schedule)
        return True

    def publish_companion_state(self, state: dict) -> bool:
        self.states.append(state)
        return True

    def publish_preview_jpeg(self, jpeg_bytes: bytes) -> bool:
        self.previews.append(jpeg_bytes)
        return True


def test_shuffle_deck_priority_and_rolling_5_page_window(tmp_path: Path):
    db = PhotoDB(tmp_path / "deck.db")
    for idx in range(6):
        db.upsert_photo(
            guid=f"p{idx}",
            source="icloud",
            local_path=f"/tmp/p{idx}.jpg",
            width=600,
            height=800,
            caption=f"Photo {idx}",
        )
    deck = RotationDeck(db, rng=random.Random(123))
    photos = db.list_photos(include_hidden=False)

    # Window has 5 valid page names with 'today' first.
    win = deck.current_window(photos)
    names = [name for name, _, _ in win]
    assert names == ["today", "next-1", "next-2", "prev-1", "prev-2"]
    assert all(re.fullmatch(r"^[a-z0-9-]{1,12}$", n) for n in names)

    # Full pass visits every slot once before reshuffling without immediate repeat.
    seen = [win[0][2].slot_id]
    for _ in range(5):
        nxt = deck.advance(photos, step=1)
        assert nxt is not None
        seen.append(nxt.slot_id)
    assert len(set(seen)) == 6

    last_before_reshuffle = seen[-1]
    first_of_next_bag = deck.advance(photos, step=1)
    assert first_of_next_bag is not None
    assert first_of_next_bag.slot_id != last_before_reshuffle

    # Newly added photo is prioritized immediately after 'today' (at 'next-1').
    db.upsert_photo(
        guid="p-fresh",
        source="icloud",
        local_path="/tmp/fresh.jpg",
        width=600,
        height=800,
        caption="Fresh upload",
    )
    all_photos = db.list_photos(include_hidden=False)
    deck.sync_deck(all_photos, new_photo_guids=["p-fresh"])
    win_after = deck.current_window(all_photos)
    assert win_after[1][0] == "next-1"
    assert win_after[1][2].photo_guids == ("p-fresh",)
    db.close()


def test_r6pack_capability_negotiation_and_mqtt_payloads():
    assert resolve_encoding("auto", "e1004", {}) == "raw"
    assert resolve_encoding("auto", "e1004", {"encodings": ["raw", "r6pack"]}) == "r6pack"
    assert resolve_encoding("raw", "e1004", {"encodings": ["raw", "r6pack"]}) == "raw"
    assert resolve_encoding("r6pack", "e1004", {}) == "r6pack"
    assert resolve_encoding("auto", "e1001", {"encodings": ["raw", "r6pack"]}) == "raw"

    pages = [
        {"name": "today", "title": "Today", "url": "http://h/today.bin", "sha256": "a" * 64},
        {"name": "next-1", "title": "Next", "url": "http://h/next-1.bin", "sha256": "b" * 64},
    ]
    cmd_r6 = build_pages_command(pages, encoding="r6pack", now_ts=1790000000)
    assert cmd_r6["action"] == "pages"
    assert cmd_r6["pages"][0]["encoding"] == "r6pack"
    cmd_raw = build_pages_command(pages, encoding="raw", now_ts=1790000000)
    assert "encoding" not in cmd_raw["pages"][0]

    # Schedule: next 7 daily wakes, POSIX TZ, no staleness badge for art frames.
    sched = build_schedule_payload(
        datetime(2026, 8, 15, 10, 0, tzinfo=UTC),
        ["06:30"],
        "Europe/Berlin",
        home_sha256="a" * 64,
    )
    assert len(sched["wake"]) >= 7
    assert sched["wake"] == sorted(sched["wake"])
    assert sched["tz"] == "CET-1CEST,M3.5.0,M10.5.0/3"
    assert "badge" not in sched

    # HA device-based MQTT Discovery covers sensors, buttons, pause switch, selects, and image entity.
    disc = dict(
        build_ha_discovery_messages(
            "reterm-e1004-abc123", configuration_url="https://halo.example:8110"
        )
    )
    assert list(disc.keys()) == ["homeassistant/device/reterm-photos-reterm-e1004-abc123/config"]
    payload = next(iter(disc.values()))
    assert payload["device"]["configuration_url"] == "https://halo.example:8110"
    platforms = {c["platform"] for c in payload["components"].values()}
    assert {"sensor", "button", "switch", "select", "image"} <= platforms
    assert (
        payload["components"]["preview"]["image_topic"]
        == "reterm/reterm-e1004-abc123/photos/preview.jpg"
    )


def test_ssh_stager_invokes_forced_command(tmp_path: Path):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs["input"]))

    stager = SshStager(
        target="root@homehub.hf40.de",
        identity="/run/secrets/key",
        known_hosts="/config/known_hosts",
        public_base_url="http://192.168.20.5:8123/local/reterm/photos-tok123",
        rendered_dir=tmp_path / "rendered",
        runner=fake_run,
    )
    url = stager.stage("today", b"\x01\x02\x03")
    assert url == "http://192.168.20.5:8123/local/reterm/photos-tok123-today.bin"
    assert len(calls) == 1
    cmd, payload = calls[0]
    assert cmd[0] == "ssh"
    assert cmd[-2:] == ["root@homehub.hf40.de", "today"]
    assert payload == b"\x01\x02\x03"


def test_config_loads_ha_options_json(tmp_path: Path):
    opts = tmp_path / "options.json"
    opts.write_text(
        json.dumps(
            {
                "device_id": "reterm-e1004-feed01",
                "orientation": "landscape",
                "framing_mode": "mat",
                "dither_preset": "vivid",
                "schedule_times": ["07:00", "19:00"],
                "mqtt_host": "core-mosquitto",
            }
        )
    )
    cfg = load_config(options_path=opts, env={})
    assert cfg.device_id == "reterm-e1004-feed01"
    assert cfg.orientation == "landscape"
    assert cfg.framing_mode == "mat"
    assert cfg.dither_preset == "vivid"
    assert cfg.schedule_times == ["07:00", "19:00"]
    assert cfg.mqtt_host == "core-mosquitto"


def test_service_and_fastapi_end_to_end(tmp_path: Path, sample_photos_dir: Path):
    pub = RecordingPublisher("reterm-e1004-test01")
    cfg = AppConfig(
        device_id="reterm-e1004-test01",
        device_model="e1004",
        orientation="portrait",
        local_dir=str(sample_photos_dir),
        staging_mode="http",
        public_base_url="http://192.168.10.9:8099",
        state_dir=tmp_path / "state",
        frame_token="tok-secret-123",
        enable_background_loops=False,
    )
    service = PhotoFrameService(cfg, publisher=pub)
    app = create_app(service)

    with TestClient(app) as client:
        # Health & UI index
        assert client.get("/healthz").json() == {"status": "ok"}
        idx = client.get("/")
        assert idx.status_code == 200
        assert "./static/app.js" in idx.text

        # Sync local directory -> builds rolling 5-page window (4 portraits + 1 diptych of 2 landscapes = 5 slots!)
        res = client.post("/api/sync")
        assert res.status_code == 200
        st = res.json()["status"]
        assert st["counts"]["active"] == 6
        assert len(st["window"]) == 5
        assert st["encoding"] == "raw"
        assert len(pub.commands) == 1
        assert len(pub.previews) == 1

        # Frame binary endpoint enforces token & returns exact 960,000-byte raw E1004 payload.
        assert client.get("/frames/wrong-token/today.bin").status_code == 403
        raw_bin = client.get("/frames/tok-secret-123/today.bin")
        assert raw_bin.status_code == 200
        assert len(raw_bin.content) == 960_000

        # Simulate frame reporting r6pack capability via MQTT state -> auto-republishes as 640,000-byte r6pack!
        service._handle_frame_state({"battery_pct": 88, "encodings": ["raw", "r6pack"]})
        r6_bin = client.get("/frames/tok-secret-123/today.bin")
        assert r6_bin.status_code == 200
        assert len(r6_bin.content) == 640_000
        assert pub.commands[-1]["pages"][0]["encoding"] == "r6pack"

        # Navigate Next / Prev / Pause
        first_slot = st["window"][0]["slot_id"]
        st_next = client.post("/api/deck/next").json()
        assert st_next["window"][0]["slot_id"] != first_slot
        st_prev = client.post("/api/deck/prev").json()
        assert st_prev["window"][0]["slot_id"] == first_slot
        st_pause = client.post("/api/deck/pause", json={"paused": True}).json()
        assert st_pause["settings"]["paused"] is True

        # Photo listing, per-photo live preview, patch focal point, and manual upload
        photos_resp = client.get("/api/photos").json()["photos"]
        assert len(photos_resp) == 6
        guid = photos_resp[0]["guid"]

        thumb = client.get(f"/api/photos/{guid}/thumb")
        assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"

        prev_img = client.get(
            f"/api/photos/{guid}/preview",
            params={"proof": "measured", "framing_mode": "smart_crop", "focal_x": 0.3, "focal_y": 0.4},
        )
        assert prev_img.status_code == 200 and len(prev_img.content) > 1000

        patched = client.patch(
            f"/api/photos/{guid}",
            json={"pinned": True, "framing_override": "mat", "preset_override": "atkinson"},
        )
        assert patched.status_code == 200
        assert patched.json()["photo"]["pinned"] is True
        assert patched.json()["photo"]["framing_override"] == "mat"

        upload_bytes = make_jpeg_bytes(600, 800, (90, 180, 120))
        up = client.post(
            "/api/photos/upload",
            files={"file": ("garden.jpg", upload_bytes, "image/jpeg")},
            data={"caption": "Garden bloom"},
        )
        assert up.status_code == 200
        assert up.json()["photo"]["source"] == "manual"
        assert up.json()["photo"]["caption"] == "Garden bloom"
