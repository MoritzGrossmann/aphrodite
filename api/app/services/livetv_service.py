"""
Live TV channel logos: badges for quality and language, custom logos, restore.

Jellyfin channels have no media streams. The data lives on the channel item itself:
``Height`` (resolution dropdown in the metadata editor) and ``OriginalLanguage``.

This module only needs the standard library and Pillow. The Jellyfin client is
passed in and has to provide ``list_channels``, ``get_image`` and ``set_image``.
"""

import asyncio
import hashlib
import io
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps

CANVAS = (800, 450)
BADGE_HEIGHT = 84
MARGIN = 20
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

QUALITIES = ["SD", "SD PAL", "HD", "FHD", "UHD"]
LANGUAGE_ALIASES = {"deu": "de", "ger": "de", "eng": "en", "fra": "fr", "fre": "fr",
                    "ita": "it", "spa": "es", "tur": "tr", "pol": "pl"}
COLORS = {"SD": (90, 90, 90), "SD PAL": (90, 90, 90), "HD": (30, 100, 200),
          "FHD": (20, 130, 110), "UHD": (150, 90, 10), "language": (40, 40, 40)}

_CHANNEL_ID = re.compile(r"^[0-9a-fA-F]{32}$")


class LiveTvError(Exception):
    """Error with a message that can be shown to the user."""


def detect_quality(channel: Dict[str, Any]) -> Optional[str]:
    height = channel.get("Height") or 0
    if height >= 2000:
        return "UHD"
    if height >= 1000:
        return "FHD"
    if height >= 700:
        return "HD"
    if height >= 560:
        return "SD PAL"
    if height > 0:
        return "SD"
    # Nothing set in the metadata: fall back to the channel name
    name = (channel.get("Name") or "").upper()
    for pattern, quality in ((r"\b(UHD|4K)\b", "UHD"), (r"\b(FHD|FULL ?HD)\b", "FHD"),
                             (r"\bHD\b", "HD"), (r"\bSD\b", "SD")):
        if re.search(pattern, name):
            return quality
    return None


def detect_language(channel: Dict[str, Any]) -> Optional[str]:
    code = (channel.get("OriginalLanguage") or "").strip().lower()
    if not code:
        return None
    return LANGUAGE_ALIASES.get(code, code.split("-")[0]).upper()


def load_image(data: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        raise LiveTvError("Das Bild kann nicht gelesen werden (SVG wird nicht unterstützt).") from exc
    return ImageOps.exif_transpose(image).convert("RGBA")


def render(original: bytes, quality: Optional[str], language: Optional[str],
           font_path: Optional[str] = None) -> bytes:
    """Put the logo on a transparent 16:9 canvas with the badges in a row below it."""
    logo = load_image(original)
    canvas = Image.new("RGBA", CANVAS, (0, 0, 0, 0))
    box = (CANVAS[0] - 2 * MARGIN, CANVAS[1] - BADGE_HEIGHT - 3 * MARGIN)
    scale = min(box[0] / logo.width, box[1] / logo.height)
    logo = logo.resize((max(1, round(logo.width * scale)), max(1, round(logo.height * scale))), Image.LANCZOS)
    canvas.alpha_composite(logo, ((CANVAS[0] - logo.width) // 2, MARGIN + (box[1] - logo.height) // 2))

    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype(font_path, 52) if font_path else ImageFont.load_default(52)
    except OSError:
        font = ImageFont.load_default(52)

    def badge(text: str, color, right: bool):
        width = round(draw.textlength(text, font=font)) + 48
        x = CANVAS[0] - MARGIN - width if right else MARGIN
        y = CANVAS[1] - MARGIN - BADGE_HEIGHT
        draw.rounded_rectangle((x, y, x + width, y + BADGE_HEIGHT), radius=16,
                               fill=color + (235,), outline=(255, 255, 255, 200), width=3)
        draw.text((x + width / 2, y + BADGE_HEIGHT / 2), text, font=font, fill="white", anchor="mm")

    if language:
        badge(language, COLORS["language"], right=False)
    if quality:
        badge(quality, COLORS.get(quality, COLORS["language"]), right=True)

    out = io.BytesIO()
    canvas.save(out, "PNG")
    return out.getvalue()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


class LiveTvService:
    def __init__(self, client, data_dir: str, font_path: Optional[str] = None):
        self.client = client
        self.root = Path(data_dir) / "livetv"
        self.font_path = font_path
        # One change at a time, so two requests cannot mix up originals and badged images
        self._lock = asyncio.Lock()

    # ---- state on disk -------------------------------------------------
    def _dir(self, channel_id: str) -> Path:
        if not _CHANNEL_ID.match(channel_id or ""):
            raise LiveTvError("Ungültige Sender-ID.")
        return self.root / channel_id.lower()

    def _state(self, channel_id: str) -> Dict[str, Any]:
        try:
            return json.loads((self._dir(channel_id) / "state.json").read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_state(self, channel_id: str, state: Dict[str, Any]) -> None:
        directory = self._dir(channel_id)
        directory.mkdir(parents=True, exist_ok=True)
        _write_atomic(directory / "state.json", json.dumps(state).encode("utf-8"))

    # ---- helpers -------------------------------------------------------
    async def _channel(self, channel_id: str) -> Dict[str, Any]:
        self._dir(channel_id)
        for channel in await self.client.list_channels():
            if channel["Id"].lower() == channel_id.lower():
                return channel
        raise LiveTvError("Sender nicht gefunden.")

    async def _current_original(self, channel_id: str) -> bytes:
        """
        Return the image without badges. If Jellyfin still shows our badged image,
        that is the stored original. Otherwise the image was replaced (guide
        refresh, manual upload in Jellyfin) and becomes the new original.
        """
        current = await self.client.get_image(channel_id)
        original_file = self._dir(channel_id) / "original.bin"
        state = self._state(channel_id)
        if original_file.exists() and (current is None or _digest(current) == state.get("applied_hash")):
            return original_file.read_bytes()
        if current is None:
            raise LiveTvError("Der Sender hat noch kein Logo. Bitte zuerst eines hochladen.")
        original_file.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(original_file, current)
        return current

    async def _upload(self, channel_id: str, data: bytes, content_type: str) -> str:
        await self.client.set_image(channel_id, data, content_type)
        # Hash what Jellyfin actually serves, not what was sent
        served = await self.client.get_image(channel_id)
        return _digest(served if served is not None else data)

    async def _apply(self, channel: Dict[str, Any]) -> Dict[str, Any]:
        channel_id = channel["Id"]
        original = await self._current_original(channel_id)
        state = self._state(channel_id)
        quality = self._choice(state, "quality", detect_quality(channel))
        language = self._choice(state, "language", detect_language(channel))
        if not quality and not language:
            raise LiveTvError("Weder Qualität noch Sprache bekannt.")
        state["applied_hash"] = await self._upload(
            channel_id, render(original, quality, language, self.font_path), "image/png")
        state["applied"] = {"quality": quality, "language": language}
        self._save_state(channel_id, state)
        return state["applied"]

    @staticmethod
    def _choice(state: Dict[str, Any], key: str, detected: Optional[str]) -> Optional[str]:
        override = state.get(key)  # None = automatic, "" = no badge
        return detected if override is None else (override or None)

    # ---- public operations ---------------------------------------------
    async def channels(self):
        result = []
        for channel in await self.client.list_channels():
            state = self._state(channel["Id"])
            result.append({
                "id": channel["Id"],
                "name": channel.get("Name", ""),
                "number": channel.get("ChannelNumber") or channel.get("Number"),
                "detected_quality": detect_quality(channel),
                "detected_language": detect_language(channel),
                "quality": state.get("quality"),
                "language": state.get("language"),
                "applied": state.get("applied"),
                "has_original": (self._dir(channel["Id"]) / "original.bin").exists(),
                "image_tag": (channel.get("ImageTags") or {}).get("Primary"),
            })
        return result

    async def set_override(self, channel_id: str, quality: Optional[str], language: Optional[str]):
        if quality and quality not in QUALITIES:
            raise LiveTvError("Unbekannte Qualität.")
        if language and not re.fullmatch(r"[A-Za-z]{2,3}", language):
            raise LiveTvError("Sprache bitte als Kürzel angeben, z. B. DE oder EN.")
        async with self._lock:
            state = self._state(channel_id)
            state["quality"] = quality
            state["language"] = language.upper() if language else language
            self._save_state(channel_id, state)

    async def apply(self, channel_id: str):
        async with self._lock:
            return await self._apply(await self._channel(channel_id))

    async def reapply_all(self):
        """Set the badges again on every channel where Jellyfin replaced the image."""
        summary = {"reapplied": 0, "unchanged": 0, "failed": []}
        async with self._lock:
            for channel in await self.client.list_channels():
                state = self._state(channel["Id"])
                if not state.get("applied"):
                    continue
                try:
                    current = await self.client.get_image(channel["Id"])
                    wanted = {
                        "quality": self._choice(state, "quality", detect_quality(channel)),
                        "language": self._choice(state, "language", detect_language(channel)),
                    }
                    if current is not None and _digest(current) == state.get("applied_hash") \
                            and wanted == state["applied"]:
                        summary["unchanged"] += 1
                        continue
                    await self._apply(channel)
                    summary["reapplied"] += 1
                except Exception as exc:
                    summary["failed"].append({"name": channel.get("Name", ""), "error": str(exc)})
        return summary

    async def replace_logo(self, channel_id: str, data: bytes):
        """Use an uploaded file as the new logo. Active badges are put on it again."""
        if len(data) > MAX_UPLOAD_BYTES:
            raise LiveTvError("Die Datei ist größer als 10 MB.")
        png = io.BytesIO()
        load_image(data).save(png, "PNG")
        async with self._lock:
            channel = await self._channel(channel_id)
            state = self._state(channel_id)
            original_file = self._dir(channel_id) / "original.bin"
            original_file.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(original_file, png.getvalue())
            had_badges = bool(state.pop("applied", None))
            state["applied_hash"] = await self._upload(channel_id, png.getvalue(), "image/png")
            self._save_state(channel_id, state)
            if had_badges:
                await self._apply(channel)

    async def restore(self, channel_id: str):
        async with self._lock:
            original_file = self._dir(channel_id) / "original.bin"
            if not original_file.exists():
                raise LiveTvError("Für diesen Sender ist kein Original gespeichert.")
            state = self._state(channel_id)
            current = await self.client.get_image(channel_id)
            # Do not overwrite a newer logo that Jellyfin has set in the meantime
            if current is None or _digest(current) == state.get("applied_hash"):
                data = original_file.read_bytes()
                kind = (Image.open(io.BytesIO(data)).format or "PNG").lower()
                state["applied_hash"] = await self._upload(channel_id, data, f"image/{kind}")
            state.pop("applied", None)
            self._save_state(channel_id, state)
