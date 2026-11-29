"""FastAPI REST API, frame binary server, and Ingress-safe static UI."""

from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..service import PhotoFrameService
from ..staging import validate_page_name

STATIC_DIR = Path(__file__).resolve().parent / "static"


class PhotoPatch(BaseModel):
    pinned: bool | None = None
    hidden: bool | None = None
    framing_override: str | None = None
    preset_override: str | None = None
    focal_x: float | None = None
    focal_y: float | None = None
    caption: str | None = None


class PauseBody(BaseModel):
    paused: bool


def create_app(service: PhotoFrameService) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(title="reterm Photos", version="0.1.0", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/frames/{token}/{page}.bin")
    async def serve_frame_bin(token: str, page: str) -> Response:
        if not secrets.compare_digest(token, service.frame_token):
            raise HTTPException(status_code=403, detail="Invalid frame token")
        try:
            validate_page_name(page)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        path = service.config.rendered_dir / f"{page}.bin"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Frame page not staged")
        return Response(
            content=path.read_bytes(),
            media_type="application/octet-stream",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        return await asyncio.to_thread(service.status_snapshot)

    @app.get("/api/photos")
    async def api_photos(include_hidden: bool = True) -> dict[str, Any]:
        records = await asyncio.to_thread(
            service.db.list_photos, include_hidden=include_hidden
        )
        return {"photos": [r.to_dict() for r in records]}

    @app.patch("/api/photos/{guid}")
    async def api_patch_photo(guid: str, body: PhotoPatch) -> dict[str, Any]:
        patch = body.model_dump(exclude_unset=True)
        rec = await asyncio.to_thread(service.update_photo, guid, patch)
        if rec is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        return {"photo": rec.to_dict(), "status": await asyncio.to_thread(service.status_snapshot)}

    @app.post("/api/photos/{guid}/show")
    async def api_show_photo(guid: str) -> dict[str, Any]:
        rec = await asyncio.to_thread(service.db.get_photo, guid)
        if rec is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        await asyncio.to_thread(service.show_photo_now, guid)
        return await asyncio.to_thread(service.status_snapshot)

    @app.get("/api/photos/{guid}/thumb")
    async def api_photo_thumb(guid: str) -> FileResponse:
        try:
            path = await asyncio.to_thread(service.thumbnail_path, guid)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/api/photos/{guid}/preview")
    async def api_photo_preview(
        guid: str,
        proof: str = Query("working", pattern="^(original|working|measured)$"),
        framing_mode: str | None = None,
        dither_preset: str | None = None,
        focal_x: float | None = Query(None, ge=0.0, le=1.0),
        focal_y: float | None = Query(None, ge=0.0, le=1.0),
    ) -> Response:
        try:
            jpeg = await asyncio.to_thread(
                service.render_photo_preview_bytes,
                guid,
                proof=proof,
                framing_mode=framing_mode or None,
                dither_preset=dither_preset or None,
                focal_x=focal_x,
                focal_y=focal_y,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/photos/upload")
    async def api_upload_photo(
        file: Annotated[UploadFile, File(...)],
        caption: Annotated[str, Form()] = "",
    ) -> dict[str, Any]:
        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail="Empty file")
        rec = await asyncio.to_thread(
            service.upload_photo, file.filename or "upload.jpg", content, caption=caption
        )
        return {"photo": rec.to_dict(), "status": await asyncio.to_thread(service.status_snapshot)}

    @app.get("/api/pages/{page_name}/preview")
    async def api_page_preview(
        page_name: str,
        proof: str = Query("working", pattern="^(original|working|measured)$"),
    ) -> Response:
        try:
            validate_page_name(page_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        variant = "framed" if proof == "original" else proof
        path = service.config.rendered_dir / f"{page_name}-{variant}.jpg"
        if not path.is_file():
            await asyncio.to_thread(service.publish_deck)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Preview not available")
        return Response(
            content=path.read_bytes(),
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/deck/next")
    async def api_deck_next() -> dict[str, Any]:
        await asyncio.to_thread(service.next_photo)
        return await asyncio.to_thread(service.status_snapshot)

    @app.post("/api/deck/prev")
    async def api_deck_prev() -> dict[str, Any]:
        await asyncio.to_thread(service.prev_photo)
        return await asyncio.to_thread(service.status_snapshot)

    @app.post("/api/deck/pause")
    async def api_deck_pause(body: PauseBody) -> dict[str, Any]:
        await asyncio.to_thread(service.update_settings, {"paused": body.paused})
        return await asyncio.to_thread(service.status_snapshot)

    @app.post("/api/sync")
    async def api_sync() -> dict[str, Any]:
        sync_state = await asyncio.to_thread(service.sync_sources, publish=True)
        return {
            "sync": sync_state,
            "status": await asyncio.to_thread(service.status_snapshot),
        }

    @app.patch("/api/settings")
    async def api_patch_settings(patch: dict[str, Any]) -> dict[str, Any]:
        await asyncio.to_thread(service.update_settings, patch)
        return await asyncio.to_thread(service.status_snapshot)

    @app.get("/api/ota")
    async def api_ota_status() -> dict[str, Any]:
        return await asyncio.to_thread(service.ota.snapshot)

    @app.post("/api/ota/check")
    async def api_ota_check() -> dict[str, Any]:
        await asyncio.to_thread(service.ota.check_releases)
        return await asyncio.to_thread(service.ota.snapshot)

    @app.post("/api/ota/{frame_id}/install")
    async def api_ota_install(frame_id: str) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(service.ota.install_update, frame_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ota": payload, "fleet_ota": await asyncio.to_thread(service.ota.snapshot)}

    return app
