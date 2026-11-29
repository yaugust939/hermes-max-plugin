"""
Raw media upload helpers for MAX Messenger Bot API.

Bypasses the official @maxhub/max-bot-api SDK's token-loss bug
by calling the raw getUploadUrl endpoint and manual multipart upload.
Adapted from openclaw-max-messenger/src/upload-file.ts
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)

MAX_API_BASE = "https://platform-api2.max.ru"

# MAX отклоняет загрузку, если имя файла длиннее 200 символов (ограничение
# введено в ноябре 2026, см. docs-api/use-cases/sending-messages/media).
MAX_FILENAME_LIMIT = 200

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".heic"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".webm", ".mkv"}
AUDIO_EXTS = {".mp3", ".ogg", ".wav", ".m4a", ".opus", ".flac"}


def resolve_upload_type(
    ext: str = "",
    content_type: str = "",
) -> str:
    """Determine MAX upload type from file extension or MIME type."""
    bare_ext = ext.lstrip(".").lower()
    if content_type.startswith("image/") or bare_ext in {e.lstrip(".") for e in IMAGE_EXTS}:
        return "image"
    if content_type.startswith("video/") or bare_ext in {e.lstrip(".") for e in VIDEO_EXTS}:
        return "video"
    if content_type.startswith("audio/") or bare_ext in {e.lstrip(".") for e in AUDIO_EXTS}:
        return "audio"
    return "file"


def _ext_to_upload_type(ext: str) -> str:
    ext = ext.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return "file"


def safe_filename(name: str) -> str:
    """Укорачивает имя файла до лимита MAX (200 символов), сохраняя расширение."""
    name = (name or "file").strip() or "file"
    if len(name) <= MAX_FILENAME_LIMIT:
        return name
    suffix = Path(name).suffix
    keep = MAX_FILENAME_LIMIT - len(suffix)
    if keep <= 0:
        return name[:MAX_FILENAME_LIMIT]
    return f"{name[:keep]}{suffix}"


def extract_upload_token(payload: dict) -> str:
    """Достаёт токен вложения из ответа MAX.

    Форматы ответа различаются по типу:
    - audio/video: ``{"url": ..., "token": "..."}``
    - file: ``{"fileId": ..., "token": "..."}``
    - image: ``{"photos": {"photoIds": {"token": "..."}}}``
    """
    if not isinstance(payload, dict):
        return ""
    token = payload.get("token")
    if token:
        return str(token)
    photos = payload.get("photos")
    if isinstance(photos, dict):
        photo_ids = photos.get("photoIds")
        if isinstance(photo_ids, dict):
            if photo_ids.get("token"):
                return str(photo_ids["token"])
            for value in photo_ids.values():
                if isinstance(value, dict) and value.get("token"):
                    return str(value["token"])
    return ""


async def raw_upload(
    session: aiohttp.ClientSession,
    token: str,
    file_path: str,
    upload_type: Optional[str] = None,
) -> dict:
    """Upload a file to MAX API using two-step raw multipart upload.

    Step 1: POST /uploads?type={type} -> get upload URL
    Step 2: POST multipart/form-data to upload URL -> get file token

    Returns attachment dict: {"type": "image", "payload": {"token": "..."}}
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    if not upload_type:
        upload_type = _ext_to_upload_type(path.suffix.lower())

    headers = {"Authorization": token}
    logger.debug("MAX upload: requesting upload URL for type=%s file=%s", upload_type, path.name)

    async with session.post(
        f"{MAX_API_BASE}/uploads",
        params={"type": upload_type},
        headers=headers,
    ) as resp:
        resp.raise_for_status()
        info = await resp.json()

    upload_url = info.get("url", "")
    if not upload_url:
        raise ValueError(f"MAX API did not return upload URL for type '{upload_type}'")

    file_token = extract_upload_token(info)
    file_name = safe_filename(path.name)

    with open(file_path, "rb") as f:
        file_data = f.read()

    form = aiohttp.FormData()
    form.add_field("data", file_data, filename=file_name)

    async with session.post(upload_url, data=form) as resp:
        resp.raise_for_status()
        try:
            upload_result = await resp.json()
        except Exception:
            upload_result = {}

    if not file_token:
        file_token = extract_upload_token(upload_result)

    if not file_token:
        raise ValueError(f"MAX API did not return upload token for type '{upload_type}'")

    logger.info("MAX upload: %s загружен, токен вложения получен (%d симв.)", file_name, len(file_token))

    return {"type": upload_type, "payload": {"token": file_token}}


async def upload_and_send_media(
    session: aiohttp.ClientSession,
    token: str,
    chat_id: str,
    file_path: str,
    caption: str = "",
    upload_type: Optional[str] = None,
) -> Tuple[str, str]:
    """Upload media and send it as a message. Returns (message_id, error_message)."""
    try:
        attachment = await raw_upload(session, token, file_path, upload_type)
    except Exception as e:
        logger.error("MAX media upload failed: %s", e)
        return "", str(e)

    body: dict = {
        "text": caption or Path(file_path).name,
        "attachments": [attachment],
    }

    headers = {"Authorization": token, "Content-Type": "application/json"}

    async with session.post(
        f"{MAX_API_BASE}/messages",
        params={"chat_id": chat_id},
        json=body,
        headers=headers,
    ) as resp:
        if resp.status != 200:
            error_text = await resp.text()
            logger.error("MAX send media failed: %s %s", resp.status, error_text[:200])
            return "", f"HTTP {resp.status}: {error_text[:100]}"
        result = await resp.json()
        return str(result.get("message_id", "")), ""
