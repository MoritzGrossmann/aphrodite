"""Routes for Live TV channel logos and the page that manages them."""

import base64
import os
from pathlib import Path
from typing import Optional

import aiohttp
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from app.services.jellyfin_service import get_jellyfin_service
from app.services.livetv_service import MAX_UPLOAD_BYTES, LiveTvError, LiveTvService
from aphrodite_logging import get_logger

logger = get_logger("aphrodite.api.livetv", service="api")


class JellyfinChannelClient:
    async def _request(self, method: str, path: str, **kwargs):
        jellyfin = get_jellyfin_service()
        await jellyfin._load_jellyfin_settings()
        if not jellyfin.base_url or not jellyfin.api_key:
            raise LiveTvError("Jellyfin ist noch nicht konfiguriert.")
        headers = {"Authorization": f'MediaBrowser Token="{jellyfin.api_key}"'}
        headers.update(kwargs.pop("headers", {}))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            async with session.request(method, jellyfin.base_url.rstrip("/") + path,
                                       headers=headers, **kwargs) as response:
                return response.status, await response.read()

    async def list_channels(self):
        import json
        params = {"Fields": "Height", "EnableImages": "true", "AddCurrentProgram": "false"}
        user_id = get_jellyfin_service().user_id
        if user_id:
            params["UserId"] = user_id
        status, body = await self._request("GET", "/LiveTv/Channels", params=params)
        if status != 200:
            raise LiveTvError(f"Jellyfin liefert die Senderliste nicht (HTTP {status}).")
        return json.loads(body).get("Items", [])

    async def get_image(self, channel_id: str) -> Optional[bytes]:
        status, body = await self._request("GET", f"/Items/{channel_id}/Images/Primary")
        if status == 404:
            return None
        if status != 200:
            raise LiveTvError(f"Logo konnte nicht geladen werden (HTTP {status}).")
        return body

    async def set_image(self, channel_id: str, data: bytes, content_type: str) -> None:
        status, _ = await self._request(
            "POST", f"/Items/{channel_id}/Images/Primary",
            data=base64.b64encode(data), headers={"Content-Type": content_type})
        if status not in (200, 204):
            raise LiveTvError(f"Jellyfin hat das Logo nicht angenommen (HTTP {status}).")


def _font_path() -> Optional[str]:
    root = Path(__file__).resolve().parents[3]
    for candidate in (root / "assets" / "fonts", root / "fonts", Path("/app/assets/fonts")):
        font = candidate / "IBMPlexSansCondensed-Bold.ttf"
        if font.exists():
            return str(font)
    return None


service = LiveTvService(
    JellyfinChannelClient(),
    os.getenv("APHRODITE_DATA_DIR", str(Path(__file__).resolve().parents[3] / "data")),
    _font_path(),
)

router = APIRouter(prefix="/api/v1/livetv", tags=["Live TV"])
page_router = APIRouter()


class Override(BaseModel):
    quality: Optional[str] = None  # None = automatic, "" = no badge
    language: Optional[str] = None


async def _run(operation):
    try:
        return await operation
    except LiveTvError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error(f"Live TV request failed: {exc}", exc_info=True)
        raise HTTPException(status_code=502, detail="Anfrage fehlgeschlagen, Details im Log.")


@page_router.get("/live-tv", include_in_schema=False)
async def livetv_page():
    return FileResponse(Path(__file__).resolve().parents[1] / "static_pages" / "livetv.html")


@router.get("/channels")
async def channels():
    return await _run(service.channels())


@router.get("/channels/{channel_id}/image")
async def channel_image(channel_id: str):
    async def load():
        service._dir(channel_id)  # validates the id
        return await service.client.get_image(channel_id)

    data = await _run(load())
    if data is None:
        raise HTTPException(status_code=404, detail="Kein Logo")
    media_type = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
    if data.startswith(b"GIF"):
        media_type = "image/gif"
    elif data[8:12] == b"WEBP":
        media_type = "image/webp"
    return Response(data, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.put("/channels/{channel_id}/badges")
async def set_badges(channel_id: str, override: Override):
    await _run(service.set_override(channel_id, override.quality, override.language))
    return {"success": True}


@router.post("/channels/{channel_id}/apply")
async def apply(channel_id: str):
    return await _run(service.apply(channel_id))


@router.post("/channels/{channel_id}/logo")
async def upload_logo(channel_id: str, request: Request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Die Datei ist größer als 10 MB.")
    await _run(service.replace_logo(channel_id, bytes(data)))
    return {"success": True}


@router.post("/channels/{channel_id}/restore")
async def restore(channel_id: str):
    await _run(service.restore(channel_id))
    return {"success": True}


@router.post("/reapply")
async def reapply():
    return await _run(service.reapply_all())
