"""Tests for Apple iCloud Shared Album (Shared Streams webstream) source."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from conftest import make_jpeg_bytes

from reterm_photos.db import PhotoDB
from reterm_photos.sources import (
    ICloudSharedAlbumSource,
    initial_partition_host,
    parse_album_token,
)


def test_parse_album_token_variants():
    assert parse_album_token("https://www.icloud.com/sharedalbum/#B0z5qAGN1J1234") == "B0z5qAGN1J1234"
    assert parse_album_token("https://www.icloud.com/sharedalbum/de-de/#B0z5qAGN1J1234") == "B0z5qAGN1J1234"
    assert parse_album_token("B0z5qAGN1J1234") == "B0z5qAGN1J1234"
    assert initial_partition_host("B0z5qAGN1J1234").endswith("-sharedstreams.icloud.com")
    with pytest.raises(ValueError):
        parse_album_token("not valid !@#")


def test_icloud_330_redirect_video_filter_incremental_and_pruning(tmp_path: Path):
    db = PhotoDB(tmp_path / "photos.db")
    originals = tmp_path / "originals"

    img_a = make_jpeg_bytes(800, 1200, (180, 80, 60), exif_date="2026:08:15 09:30:00")
    img_b = make_jpeg_bytes(1200, 800, (60, 120, 190), exif_date="2026:08:16 14:15:00")

    state = {
        "phase": 1,
        "webstream_hosts": [],
        "asset_url_calls": [],
        "downloads": [],
        "outage": False,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if state["outage"]:
            return httpx.Response(503, text="Service Unavailable")

        host = request.url.host
        path = request.url.path

        if path.endswith("/sharedstreams/webstream"):
            state["webstream_hosts"].append(host)
            if host != "p42-sharedstreams.icloud.com":
                return httpx.Response(
                    330,
                    headers={"X-Apple-MMe-Host": "p42-sharedstreams.icloud.com"},
                    json={"X-Apple-MMe-Host": "p42-sharedstreams.icloud.com"},
                )

            photos = [
                # Pure video -> must be skipped
                {
                    "photoGuid": "vid-1",
                    "mediaAssetType": "video",
                    "caption": "Clip",
                    "derivatives": {
                        "720p": {"checksum": "cs-vid", "width": 1280, "height": 720, "fileSize": 5000000}
                    },
                },
                # Normal photo with 2 still resolutions -> pick larger 2048
                {
                    "photoGuid": "photo-a",
                    "caption": "Alps hike",
                    "contributorFirstName": "Enno",
                    "contributorLastName": "L",
                    "dateCreated": "2026-08-15T09:30:00Z",
                    "derivatives": {
                        "342": {"checksum": "cs-a-small", "width": 342, "height": 512, "fileSize": 10000},
                        "2048": {"checksum": "cs-a-big", "width": 800, "height": 1200, "fileSize": 120000},
                    },
                },
            ]
            if state["phase"] == 1:
                # Live Photo: still image + .mov video derivative -> keep still, skip .mov!
                photos.append(
                    {
                        "photoGuid": "photo-b",
                        "caption": "Beach sunset",
                        "dateCreated": "2026-08-16T14:15:00Z",
                        "derivatives": {
                            "720p": {
                                "checksum": "cs-b-mov",
                                "width": 1920,
                                "height": 1080,
                                "mediaAssetType": "video",
                                "fileSize": 2000000,
                            },
                            "2048": {
                                "checksum": "cs-b-still",
                                "width": 1200,
                                "height": 800,
                                "fileSize": 140000,
                            },
                        },
                    }
                )
            return httpx.Response(200, json={"streamName": "Family", "photos": photos})

        if path.endswith("/sharedstreams/webasseturls"):
            body = json.loads(request.content.decode("utf-8"))
            state["asset_url_calls"].append(body["photoGuids"])
            return httpx.Response(
                200,
                json={
                    "items": {
                        "cs-a-big": {"url_location": "cvws.icloud-content.com", "url_path": "/a.jpg?tok=1"},
                        "cs-b-still": {"url_location": "cvws.icloud-content.com", "url_path": "/b.jpg?tok=1"},
                        "cs-b-mov": {"url_location": "cvws.icloud-content.com", "url_path": "/b.mov?tok=1"},
                    }
                },
            )

        if path == "/a.jpg":
            state["downloads"].append("a")
            return httpx.Response(200, content=img_a)
        if path == "/b.jpg":
            state["downloads"].append("b")
            return httpx.Response(200, content=img_b)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    src = ICloudSharedAlbumSource(
        "https://www.icloud.com/sharedalbum/#B0zTestAlbum123",
        db,
        originals,
        client=client,
    )

    # Sync 1: follows 330 redirect, caches p42 host, skips video, fetches 2 stills.
    r1 = src.sync()
    assert r1.ok is True
    assert r1.stream_name == "Family"
    assert sorted(r1.added) == ["photo-a", "photo-b"]
    assert db.get_photo("vid-1") is None
    rec_a = db.get_photo("photo-a")
    assert rec_a is not None
    assert rec_a.exif_date == "2026-08-15T09:30:00"
    assert rec_a.contributor == "Enno L"
    assert rec_a.width == 800 and rec_a.height == 1200
    assert Path(rec_a.local_path).is_file()
    assert len(state["asset_url_calls"]) == 1
    assert sorted(state["asset_url_calls"][0]) == ["photo-a", "photo-b"]

    # Sync 2 (no changes): goes straight to cached p42 host, makes ZERO webasseturls calls!
    prev_hosts = len(state["webstream_hosts"])
    r2 = src.sync()
    assert r2.ok is True
    assert r2.added == []
    assert state["webstream_hosts"][prev_hosts:] == ["p42-sharedstreams.icloud.com"]
    assert len(state["asset_url_calls"]) == 1  # unchanged!

    # Sync 3 (photo-b removed from album): unpinned photo-b is pruned from DB and disk.
    state["phase"] = 2
    rec_b_path = Path(db.get_photo("photo-b").local_path)
    assert rec_b_path.is_file()
    r3 = src.sync()
    assert r3.ok is True
    assert r3.pruned == ["photo-b"]
    assert db.get_photo("photo-b") is None
    assert not rec_b_path.exists()

    # Sync 4 (iCloud outage): returns ok=False, keeps cached photo-a intact!
    state["outage"] = True
    r4 = src.sync()
    assert r4.ok is False
    assert r4.total == 1
    assert db.get_photo("photo-a") is not None
    assert Path(db.get_photo("photo-a").local_path).is_file()

    client.close()
    db.close()
