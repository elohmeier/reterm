"""CLI entrypoint for reterm-photos."""

from __future__ import annotations

import logging

import uvicorn

from .config import load_config
from .service import PhotoFrameService
from .web.app import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config()
    service = PhotoFrameService(config)
    app = create_app(service)
    uvicorn.run(
        app,
        host=config.bind_host,
        port=config.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
