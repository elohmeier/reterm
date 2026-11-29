"""Pluggable frame binary staging: direct HTTP (HA App / LAN) or SSH forced-command (halo -> homehub)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Protocol

PAGE_NAME_RE = re.compile(r"^[a-z0-9-]{1,12}$")


def validate_page_name(name: str) -> str:
    if not PAGE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid reterm page name: {name!r}")
    return name


class FrameStager(Protocol):
    def stage(self, page_name: str, data: bytes) -> str:
        """Persist or upload the packed framebuffer bytes and return the frame's http:// URL."""
        ...


class HttpStager:
    """Stages .bin files locally so FastAPI serves them at /frames/<token>/<page>.bin."""

    def __init__(self, rendered_dir: Path, public_base_url: str, frame_token: str) -> None:
        self.rendered_dir = rendered_dir
        self.public_base_url = public_base_url.rstrip("/")
        self.frame_token = frame_token
        self.rendered_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, page_name: str) -> Path:
        validate_page_name(page_name)
        return self.rendered_dir / f"{page_name}.bin"

    def stage(self, page_name: str, data: bytes) -> str:
        validate_page_name(page_name)
        self.rendered_dir.mkdir(parents=True, exist_ok=True)
        dest = self.path_for(page_name)
        tmp = dest.with_suffix(".bin.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        base = self.public_base_url or "http://127.0.0.1:8099"
        return f"{base}/frames/{self.frame_token}/{page_name}.bin"


class SshStager:
    """Pipes packed bytes over SSH to a forced-command receiver (reterm-calendar style)."""

    def __init__(
        self,
        *,
        target: str,
        identity: str,
        known_hosts: str,
        public_base_url: str,
        rendered_dir: Path | None = None,
        runner=subprocess.run,
    ) -> None:
        self.target = target
        self.identity = identity
        self.known_hosts = known_hosts
        self.public_base_url = public_base_url.removesuffix(".bin").rstrip("/")
        self.rendered_dir = rendered_dir
        self._runner = runner

    def stage(self, page_name: str, data: bytes) -> str:
        validate_page_name(page_name)
        if self.rendered_dir is not None:
            self.rendered_dir.mkdir(parents=True, exist_ok=True)
            dest = self.rendered_dir / f"{page_name}.bin"
            tmp = dest.with_suffix(".bin.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)

        self._runner(
            [
                "ssh",
                "-T",
                "-i",
                self.identity,
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "IdentityAgent=none",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"UserKnownHostsFile={self.known_hosts}",
                self.target,
                page_name,
            ],
            input=data,
            check=True,
            timeout=60,
        )
        return f"{self.public_base_url}-{page_name}.bin"
