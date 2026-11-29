"""
MAX Messenger platform adapter for Hermes Agent.

Connects Hermes to MAX Messenger (max.ru) via Bot API.
Uses aiohttp for HTTP communication — long-polling for inbound messages,
REST API for outbound delivery.

MAX Bot API docs: https://dev.max.ru/docs-api
Reference: https://github.com/alexeyavdey/openclaw-max-messenger

MAX API specifics (verified against live API):
- Long polling: GET /updates?marker={marker}&timeout={n} -> {"updates": [...], "marker": N}
- Update is FLAT: {update_type, message: {sender, recipient, body}, timestamp}
- Message body: {mid, seq, text, attachments}
- Sending: POST /messages?chat_id={id}  (chat_id is a QUERY param, not body)
- Response: {"message": {body: {mid, ...}}}
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlsplit

import aiohttp

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    cache_image_from_bytes,
    cache_audio_from_bytes,
    cache_video_from_bytes,
    cache_document_from_bytes,
)
from gateway.session import SessionSource

from .pairing import PairingStore
from .security import (
    DOWNLOAD_CHUNK,
    MAX_DOWNLOAD_LIMIT,
    host_allows_token,
    validate_remote_url,
)
from .upload import raw_upload, _ext_to_upload_type

logger = logging.getLogger(__name__)

MAX_API_BASE = "https://platform-api2.max.ru"
MAX_MESSAGE_LIMIT = 4000
POLL_TIMEOUT = 30
POLL_INITIAL_BACKOFF = 1
MAX_RESTART_DELAY = 60

SUPPORTED_UPDATE_TYPES = frozenset({
    "message_created",
    "message_edited",
    "bot_started",
    "bot_added",
    "message_callback",
})

_STRIP_PREFIX_RE = re.compile(r"^max:", re.IGNORECASE)

APPROVE_MAX_ATTEMPTS = 5
APPROVE_WINDOW_SECONDS = 600

# Имена файлов, которые не отправляются наружу ни при каких условиях.
CREDENTIAL_NAMES = frozenset({
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "authorized_keys",
    "auth.json", ".env", "credentials", "credentials.json", "secrets.json",
    ".netrc", ".pgpass", "kubeconfig",
})


def _looks_like_credential(name: str) -> bool:
    lowered = (name or "").strip().lower()
    return lowered in CREDENTIAL_NAMES or lowered.startswith(("id_rsa.", "id_ed25519."))


def strip_max_prefix(raw: str) -> str:
    return _STRIP_PREFIX_RE.sub("", str(raw or ""))


class MAXAdapter(BasePlatformAdapter):
    """MAX Messenger bot adapter for Hermes Agent."""

    MAX_MESSAGE_LENGTH = 4000
    supports_code_blocks = True
    splits_long_messages = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("max"))
        extra = getattr(config, "extra", None) or {}

        self.token = (os.getenv("MAX_BOT_TOKEN") or extra.get("token", "")).strip()
        self.bot_id = (os.getenv("MAX_BOT_ID") or extra.get("bot_id", "")).strip()
        self.owner_id = (os.getenv("MAX_OWNER_ID") or str(extra.get("owner_id", ""))).strip()

        self.dm_policy = (extra.get("dm_policy") or os.getenv("MAX_DM_POLICY", "allowlist")).strip()
        self.group_policy = (extra.get("group_policy") or os.getenv("MAX_GROUP_POLICY", "open")).strip()

        allow_raw = extra.get("allow_from") or []
        self.allow_from: Set[str] = set(str(uid).strip() for uid in allow_raw if str(uid).strip())
        if self.owner_id:
            self.allow_from.add(self.owner_id)

        self._session: Optional[aiohttp.ClientSession] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._stopped = False
        self._marker: Optional[int] = None
        self._my_id: Optional[str] = None
        self._my_username: str = ""
        self._pairing = PairingStore()
        self._last_edit_text: Dict[str, str] = {}
        self._verify_ssl = (
            extra.get("verify_ssl", True)
            if isinstance(extra.get("verify_ssl"), bool)
            else os.getenv("MAX_VERIFY_SSL", "true").strip().lower() != "false"
        )
        if not self._verify_ssl:
            logger.warning(
                "MAX: проверка TLS-сертификата ОТКЛЮЧЕНА (verify_ssl=false) — "
                "допустимо только на стенде, в production запрещено",
            )

    @property
    def name(self) -> str:
        return "MAX"

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = {"Authorization": self.token}
        if extra:
            h.update(extra)
        return h

    async def _api(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 30.0,
    ) -> Any:
        """Authenticated MAX API request with rate-limit retry."""
        url = f"{MAX_API_BASE}{path}"
        headers = self._headers()
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(3):
            try:
                async with self._session.request(
                    method,
                    url,
                    json=json_body,
                    params=params,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    if resp.status == 429:
                        retry = int(resp.headers.get("Retry-After", "5"))
                        logger.warning("MAX API 429 — retry after %ds", retry)
                        await asyncio.sleep(retry)
                        continue
                    if resp.status >= 500 and attempt < 2:
                        await asyncio.sleep(2 ** (attempt + 1))
                        continue
                    if resp.status == 204 or resp.content_type == "":
                        return None
                    text = await resp.text()
                    if resp.status >= 400:
                        logger.error(
                            "MAX API error: %s %s -> %s %s",
                            method, path, resp.status, text[:300],
                        )
                        resp.raise_for_status()
                    data = json.loads(text) if text else None
                    # С ноября 2026 MAX возвращает HTTP 200 + {"success": false,
                    # "code": "...", "message": "..."} для части методов
                    # (PUT /messages, POST /subscriptions, /chats/{id}/actions).
                    # Без этой проверки ошибка выглядела как успех.
                    if isinstance(data, dict) and data.get("success") is False:
                        code = str(data.get("code") or "")
                        message = str(data.get("message") or "unknown error")
                        logger.error(
                            "MAX API rejected: %s %s -> %s %s",
                            method, path, code, message,
                        )
                        raise RuntimeError(
                            f"MAX API {code}: {message}" if code
                            else f"MAX API error: {message}"
                        )
                    return data
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt >= 2:
                    raise
                await asyncio.sleep(2 ** (attempt + 1))

        return None

    async def _get_updates(self) -> tuple:
        """Long-poll for updates from MAX API. Returns (updates, marker)."""
        params: Dict[str, Any] = {"timeout": POLL_TIMEOUT}
        if self._marker is not None:
            params["marker"] = self._marker

        result = await self._api(
            "GET",
            "/updates",
            params=params,
            timeout=POLL_TIMEOUT + 10,
        )

        if result is None:
            return [], None
        if isinstance(result, list):
            return result, None
        if isinstance(result, dict):
            updates = result.get("updates", [])
            marker = result.get("marker")
            return updates if isinstance(updates, list) else [], marker
        return [], None

    async def _get_me(self) -> dict:
        return await self._api("GET", "/me") or {}

    async def _send_message(self, body: dict, *, chat_id: str = "", user_id: str = "") -> dict:
        params: Dict[str, Any] = {}
        if chat_id:
            params["chat_id"] = chat_id
        elif user_id:
            params["user_id"] = user_id
        return await self._api("POST", "/messages", params=params, json_body=body) or {}

    async def _edit_message(self, message_id: str, body: dict) -> dict:
        return await self._api("PUT", f"/messages/{message_id}", json_body=body) or {}

    async def _send_action(self, chat_id: str, action: str = "typing_on") -> None:
        await self._api("POST", f"/chats/{chat_id}/actions", json_body={"action": action})

    async def _get_chat(self, chat_id: str) -> dict:
        return await self._api("GET", f"/chats/{chat_id}") or {}

    # ── Lifecycle ───────────────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not self.token:
            logger.error("MAX: no bot token configured")
            self._set_fatal_error("missing_token", "MAX_BOT_TOKEN not set", retryable=False)
            return False

        connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300, ssl=self._verify_ssl if self._verify_ssl else False)
        self._session = aiohttp.ClientSession(connector=connector)

        try:
            me = await self._get_me()
        except Exception as e:
            logger.error("MAX: token verification failed: %s", e)
            await self._session.close()
            self._session = None
            self._set_fatal_error("auth_failed", str(e), retryable=True)
            return False

        self._my_id = str(me.get("user_id", ""))
        self._my_username = str(me.get("username", "") or me.get("name", ""))

        if not self._my_id:
            logger.error("MAX: GET /me returned no user_id")
            await self._session.close()
            self._session = None
            self._set_fatal_error("auth_no_id", "GET /me returned no user_id", retryable=True)
            return False

        logger.info(
            "MAX: connected as @%s (id=%s) dm=%s group=%s",
            self._my_username, self._my_id, self.dm_policy, self.group_policy,
        )

        self._mark_connected()
        self._stopped = False
        self._poll_task = asyncio.create_task(self._poll_loop())
        return True

    async def disconnect(self) -> None:
        self._stopped = True
        self._mark_disconnected()

        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        if self._session:
            await self._session.close()
            self._session = None

        logger.info("MAX: disconnected")

    # ── Polling loop ────────────────────────────────────────────────────

    async def _poll_loop(self, attempt: int = 0) -> None:
        while not self._stopped and self._session:
            try:
                updates, marker = await self._get_updates()
                attempt = 0

                if marker is not None:
                    self._marker = marker

                for update in updates:
                    if self._stopped:
                        break
                    await self._process_update(update)
            except asyncio.CancelledError:
                break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                attempt += 1
                delay = min(POLL_INITIAL_BACKOFF * (2 ** (attempt - 1)), MAX_RESTART_DELAY)
                logger.warning("MAX: poll failed (attempt %d): %s — retry in %.0fs", attempt, e, delay)
                await asyncio.sleep(delay)
            except Exception as e:
                logger.error("MAX: poll critical error: %s", e, exc_info=True)
                self._set_fatal_error("poll_fatal", str(e), retryable=True)
                await self._notify_fatal_error()
                break

    # ── Update processing ───────────────────────────────────────────────

    async def _process_update(self, update: dict) -> None:
        update_type = update.get("update_type", "")
        if update_type not in SUPPORTED_UPDATE_TYPES:
            return

        if update_type == "message_created":
            await self._handle_incoming_message(update.get("message", {}), is_edit=False)
        elif update_type == "message_edited":
            await self._handle_incoming_message(update.get("message", {}), is_edit=True)
        elif update_type == "bot_started":
            await self._handle_bot_started(update)
        elif update_type == "bot_added":
            chat_id = update.get("chat_id", "")
            logger.info("MAX: bot added to chat %s", chat_id)
        elif update_type == "message_callback":
            await self._handle_callback(update)

    async def _handle_incoming_message(self, msg: dict, *, is_edit: bool = False) -> None:
        sender = msg.get("sender", {}) or {}
        recipient = msg.get("recipient", {}) or {}
        body = msg.get("body", {}) or {}

        user_id = str(sender.get("user_id", ""))
        chat_id = str(recipient.get("chat_id", ""))
        text = str(body.get("text", "") or "")
        message_id = str(body.get("mid", "") or body.get("seq", ""))

        if not user_id or not chat_id:
            return

        if self._my_id and user_id == self._my_id:
            return

        if is_edit:
            return

        chat_type = self._resolve_chat_type(recipient.get("chat_type", "dialog"))

        authorized, reason = self._check_access(user_id, chat_id, chat_type)

        if not authorized:
            if reason == "pairing" and text.strip().isdigit() and len(text.strip()) == 6:
                if self._handle_approval_code(user_id, text.strip()):
                    authorized = True
                    text = "/start"

            if not authorized:
                if reason == "pairing":
                    await self._request_pairing(user_id, chat_id, sender)
                return

        text = self._handle_bot_commands(text, chat_id, user_id)

        if not text:
            return

        display_name = str(
            sender.get("name", "")
            or sender.get("first_name", "")
            or user_id
        )

        source = SessionSource(
            platform=Platform("max"),
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=user_id,
            user_name=display_name,
        )

        timestamp_ms = msg.get("timestamp", 0)
        ts = self._safe_datetime(timestamp_ms)

        event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            source=source,
            message_id=message_id,
            timestamp=ts,
            raw_message=msg,
        )

        attachments = self._extract_attachments(body.get("attachments"))
        if attachments:
            event.attachments = attachments

        # Download + cache inbound media so the VLM (qwen3.8-max) can process
        # images / OCR, and files are accessible to the agent by path.
        media_urls, media_types = await self._cache_attachments(body.get("attachments"))
        if media_urls:
            event.media_urls = media_urls
            event.media_types = media_types

        await self.handle_message(event)

    async def _handle_bot_started(self, update: dict) -> None:
        sender = update.get("user", {}) or {}
        user_id = str(sender.get("user_id", ""))
        chat_id = str(update.get("chat_id", ""))

        if not user_id or not chat_id:
            return
        if self._my_id and user_id == self._my_id:
            return

        display_name = str(sender.get("name", "") or sender.get("first_name", "") or user_id)

        source = SessionSource(
            platform=Platform("max"),
            chat_id=chat_id,
            chat_type="dm",
            user_id=user_id,
            user_name=display_name,
        )

        event = MessageEvent(
            text="/start",
            message_type=MessageType.TEXT,
            source=source,
            message_id=f"start_{int(time.time() * 1000)}",
            timestamp=datetime.now(),
            raw_message=update,
        )
        await self.handle_message(event)

    async def _handle_callback(self, update: dict) -> None:
        callback = update.get("callback", update)

    # ── Inbound media (download + cache for VLM/agent) ──────────────────

    async def _download_attachment(self, url: str) -> bytes:
        """Скачать вложение MAX.

        Бот-токен уходит только на домены MAX (``MAX_TOKEN_HOSTS``):
        URL может быть сгенерирован моделью, поэтому произвольный хост
        не должен получать заголовок Authorization. Размер ограничен
        ``MAX_DOWNLOAD_LIMIT``; private/loopback адреса блокируются.
        """
        if not self._session:
            raise RuntimeError("MAX: not connected")

        reason = await asyncio.to_thread(validate_remote_url, url)
        if reason:
            raise ValueError(f"MAX: URL отклонён — {reason}")

        host = (urlsplit(str(url)).hostname or "").lower()
        headers = self._headers() if host_allows_token(host) else {}

        async with self._session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            resp.raise_for_status()
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK):
                total += len(chunk)
                if total > MAX_DOWNLOAD_LIMIT:
                    raise ValueError(
                        f"MAX: вложение больше {MAX_DOWNLOAD_LIMIT // (1024 * 1024)} МБ"
                    )
                chunks.append(chunk)
            return b"".join(chunks)

    async def _cache_attachments(self, raw_attachments: Any) -> tuple:
        """Download inbound attachments into local cache. Returns (urls, types)."""
        if not raw_attachments or not isinstance(raw_attachments, list):
            return [], []

        media_urls: List[str] = []
        media_types: List[str] = []

        for att in raw_attachments:
            if not isinstance(att, dict):
                continue
            atype = str(att.get("type", "") or "").lower()
            payload = att.get("payload", {}) or {}
            url = str(payload.get("url", "") or "")
            filename = str(att.get("filename", "") or payload.get("filename", "") or "")

            if not url:
                continue

            try:
                data = await self._download_attachment(url)
            except Exception as e:
                logger.warning("MAX: attachment download failed (%s): %s", filename, e)
                continue

            try:
                if atype == "image":
                    ext = Path(filename).suffix or ".jpg"
                    cached = cache_image_from_bytes(data, ext)
                    media_urls.append(cached)
                    media_types.append(f"image/{ext.lstrip('.')}")
                elif atype == "audio":
                    ext = Path(filename).suffix or ".ogg"
                    cached = cache_audio_from_bytes(data, ext)
                    media_urls.append(cached)
                    media_types.append(f"audio/{ext.lstrip('.')}")
                elif atype == "video":
                    ext = Path(filename).suffix or ".mp4"
                    cached = cache_video_from_bytes(data, ext)
                    media_urls.append(cached)
                    media_types.append(f"video/{ext.lstrip('.')}")
                else:
                    cached = cache_document_from_bytes(data, filename or "file")
                    media_urls.append(cached)
                    media_types.append("application/octet-stream")
            except Exception as e:
                logger.warning("MAX: attachment cache failed (%s): %s", filename, e)

        return media_urls, media_types

    # ── Access control ──────────────────────────────────────────────────

    def _resolve_chat_type(self, chat_type_raw: str) -> str:
        t = (chat_type_raw or "dialog").lower()
        if t == "dialog":
            return "dm"
        if t == "channel":
            return "channel"
        return "group"

    def _check_access(self, user_id: str, chat_id: str, chat_type: str) -> tuple:
        if chat_type == "dm":
            if self.dm_policy == "open":
                return True, ""
            if user_id in self.allow_from:
                return True, ""
            if self.dm_policy == "pairing":
                return False, "pairing"
            return False, "denied"
        return True, ""

    async def _request_pairing(self, user_id: str, chat_id: str, user: dict) -> None:
        existing = self._pairing.get_by_user(user_id)
        if existing and not existing.expired:
            text = (
                f"Ваш код подтверждения: **{existing.code}**\n\n"
                "Отправьте этот код в ответ или дождитесь подтверждения владельцем."
            )
        else:
            pairing = self._pairing.register(
                user_id=user_id,
                chat_id=chat_id,
                user_name=str(user.get("name", "") or user.get("first_name", "")),
            )
            text = (
                f"Добро пожаловать! Ваш код подтверждения: **{pairing.code}**\n\n"
                "Отправьте этот код в ответ или дождитесь подтверждения владельцем."
            )

        try:
            await self._send_message(
                {"text": text, "format": "markdown"},
                chat_id=chat_id,
            )
        except Exception as e:
            logger.warning("MAX: failed to send pairing code: %s", e)

    def _handle_approval_code(self, user_id: str, code: str) -> bool:
        if not self._pairing.attempts_allowed(user_id):
            logger.warning("MAX: превышен лимит попыток подтверждения (user=%s)", user_id)
            return False
        pairing = self._pairing.approve(code)
        if pairing:
            self.allow_from.add(user_id)
            return True
        self._pairing.note_attempt(user_id)
        return False

    def _handle_bot_commands(self, text: str, chat_id: str, user_id: str) -> str:
        stripped = text.strip()

        if stripped == "/approve_list":
            if user_id == self.owner_id or user_id in self.allow_from:
                pending_count = self._pairing.pending_count()
                if pending_count:
                    asyncio.create_task(
                        self._send_text_async(chat_id, f"Ожидают подтверждения: {pending_count} запросов")
                    )
                else:
                    asyncio.create_task(
                        self._send_text_async(chat_id, "Нет ожидающих запросов.")
                    )
            return ""

        if stripped.startswith("/approve ") and len(stripped) > 9:
            if user_id == self.owner_id or user_id in self.allow_from:
                code = stripped.split(" ", 1)[1].strip()
                if code:
                    pairing = self._pairing.approve(code)
                    if pairing:
                        self.allow_from.add(pairing.user_id)
                        asyncio.create_task(
                            self._send_text_async(chat_id, f"Пользователь {pairing.user_name} ({pairing.user_id}) одобрен.")
                        )
                        try:
                            asyncio.create_task(
                                self._send_message(
                                    {"text": "Ваш доступ подтверждён! Можете начинать общение."},
                                    chat_id=pairing.chat_id,
                                )
                            )
                        except Exception:
                            pass
                    else:
                        asyncio.create_task(
                            self._send_text_async(chat_id, f"Код {code} не найден или устарел.")
                        )
            return ""

        if stripped == "/mode":
            if user_id == self.owner_id:
                asyncio.create_task(
                    self._send_text_async(
                        chat_id,
                        f"Текущий режим: dm={self.dm_policy}, groups={self.group_policy}\n"
                        "Сменить: /mode open | /mode allowlist | /mode pairing",
                    )
                )
            return ""

        if stripped in ("/mode open", "/mode allowlist", "/mode pairing"):
            if user_id == self.owner_id:
                new_policy = stripped.split(" ", 1)[1].strip()
                self.dm_policy = new_policy
                asyncio.create_task(
                    self._send_text_async(chat_id, f"Режим DM изменён на: {new_policy}")
                )
            return ""

        return text

    async def _send_text_async(self, chat_id: str, text: str) -> None:
        try:
            await self._send_message(
                {"text": text, "format": "markdown"},
                chat_id=chat_id,
            )
        except Exception as e:
            logger.warning("MAX: failed to send text to %s: %s", chat_id, e)

    # ── Outbound ────────────────────────────────────────────────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if not self._session:
            return SendResult(success=False, error="Not connected")

        chat_id = strip_max_prefix(chat_id)
        body: Dict[str, Any] = {
            "text": content,
            "format": "markdown",
        }

        if reply_to:
            body["link"] = {"mid": str(reply_to), "type": "reply"}

        if metadata and metadata.get("message_id"):
            edit_id = metadata["message_id"]
            last = self._last_edit_text.get(edit_id)
            if last == content:
                return SendResult(success=True, message_id=edit_id)
            try:
                await self._edit_message(edit_id, {"text": content, "format": "markdown"})
                self._last_edit_text[edit_id] = content
                return SendResult(success=True, message_id=edit_id)
            except Exception:
                pass

        try:
            result = await self._send_message(body, chat_id=chat_id)
            msg_id = self._extract_message_id(result)
            if msg_id:
                self._last_edit_text[msg_id] = content
            return SendResult(success=True, message_id=msg_id)
        except Exception as e:
            return SendResult(success=False, error=str(e))

    async def send_typing(self, chat_id: str, metadata: Any = None) -> None:
        chat_id = strip_max_prefix(chat_id)
        try:
            await self._send_action(chat_id, "typing_on")
        except Exception:
            pass

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        chat_id = strip_max_prefix(chat_id)
        try:
            chat = await self._get_chat(chat_id)
            return {
                "name": chat.get("title", "") or chat.get("name", chat_id),
                "type": chat.get("type", "group"),
            }
        except Exception:
            return {"name": chat_id, "type": "dialog"}

    async def send_media(
        self,
        chat_id: str,
        file_path: str,
        media_type: Optional[str] = None,
        caption: str = "",
    ) -> SendResult:
        if not self._session:
            return SendResult(success=False, error="Not connected")

        safe_path = self._safe_media_path(file_path)
        if not safe_path:
            logger.warning("MAX: отправка файла отклонена (запрещённый путь)")
            return SendResult(
                success=False,
                error="Файл не разрешён к отправке: credentials или системный путь",
            )
        file_path = safe_path

        chat_id = strip_max_prefix(chat_id)
        try:
            attachment = await raw_upload(
                self._session,
                self.token,
                file_path,
                media_type,
            )
        except Exception as e:
            return SendResult(success=False, error=str(e))

        body = {
            "text": caption or Path(file_path).name,
            "attachments": [attachment],
        }

        # MAX needs a moment to process the uploaded attachment before it can
        # be attached to a message — retry on "attachment.not.ready".
        for attempt in range(5):
            try:
                result = await self._send_message(body, chat_id=chat_id)
                return SendResult(success=True, message_id=self._extract_message_id(result))
            except aiohttp.ClientResponseError as e:
                err_text = str(e)
                if e.status == 400 and "attachment.not.ready" in err_text:
                    logger.info("MAX: attachment not ready, retry %d/5", attempt + 1)
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                return SendResult(success=False, error=err_text)
            except Exception as e:
                return SendResult(success=False, error=str(e))

        return SendResult(success=False, error="attachment.not.ready after 5 retries")

    # ── Outbound media (base-adapter overrides) ─────────────────────────

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Download image URL, upload to MAX, send as attachment."""
        if not self._session:
            return SendResult(success=False, error="Not connected")
        try:
            data = await self._download_attachment(image_url)
            path = cache_image_from_bytes(data)
        except Exception as e:
            logger.warning("MAX: send_image download failed: %s", e)
            return SendResult(success=False, error=str(e))
        return await self.send_media(chat_id, path, "image", caption or "")

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        """Send a local image file as a native MAX attachment."""
        return await self.send_media(chat_id, image_path, "image", caption or "")

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        """Send a local file as a native MAX attachment."""
        return await self.send_media(chat_id, file_path, "file", caption or "")

    async def send_voice(
        self,
        chat_id: str,
        file_path: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        """Send a local audio file as a native MAX voice attachment."""
        return await self.send_media(chat_id, file_path, "audio", "")

    async def send_video(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        """Send a local video file as a native MAX attachment."""
        return await self.send_media(chat_id, file_path, "video", caption or "")

    async def send_animation(
        self,
        chat_id: str,
        animation_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Download a GIF animation URL, upload to MAX, send as image."""
        if not self._session:
            return SendResult(success=False, error="Not connected")
        try:
            data = await self._download_attachment(animation_url)
            path = cache_document_from_bytes(data, "animation.gif")
        except Exception as e:
            logger.warning("MAX: send_animation download failed: %s", e)
            return SendResult(success=False, error=str(e))
        return await self.send_media(chat_id, path, "image", caption or "")

    # ── Helpers ─────────────────────────────────────────────────────────

    def _safe_media_path(self, file_path: str) -> Optional[str]:
        """Разрешает локальный файл к отправке (защита от утечки секретов).

        Использует `validate_media_delivery_path` Hermes: разрешены кэши
        платформы и обычные файлы, запрещены `~/.ssh`, `~/.aws`, `.env`,
        `auth.json`, `pairing/` и прочие credential-хранилища.
        Если хелпер недоступен (другая версия Hermes) — работает локальный
        denylist по именам секретов.
        """
        try:
            from gateway.platforms.base import validate_media_delivery_path
        except Exception:  # noqa: BLE001 — старые версии Hermes
            validate_media_delivery_path = None  # type: ignore[assignment]

        if validate_media_delivery_path is not None:
            try:
                allowed = validate_media_delivery_path(file_path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("MAX: проверка пути упала: %s", exc)
                return None
            if not allowed:
                return None
            # Дополнительный слой: Hermes допускает обычные файлы, но ключи и
            # секреты, скопированные в /tmp, отправлять нельзя.
            if _looks_like_credential(Path(allowed).name):
                return None
            return allowed

        try:
            resolved = Path(os.path.expanduser(str(file_path))).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
        if not resolved.is_file():
            return None
        lowered = str(resolved).lower()
        denied = (
            "/.ssh/", "/.aws/", "/.gnupg/", "/.hermes/auth.json",
            "/.hermes/.env", "/.hermes/secrets", "/.hermes/pairing/",
            "/etc/shadow", "/etc/passwd",
        )
        if any(marker in lowered for marker in denied) or resolved.name in {
            "auth.json", ".env", "credentials", "id_rsa", "id_ed25519",
        }:
            return None
        return str(resolved)

    @staticmethod
    def _extract_message_id(result: Any) -> str:
        if isinstance(result, dict):
            msg = result.get("message", {}) or {}
            body = msg.get("body", {}) or {}
            return str(body.get("mid", "") or msg.get("mid", ""))
        return ""

    @staticmethod
    def _safe_datetime(timestamp_ms: Any) -> datetime:
        try:
            ts = float(timestamp_ms or 0)
            if ts > 1e12:
                ts = ts / 1000
            return datetime.fromtimestamp(ts) if ts > 0 else datetime.now()
        except (OSError, ValueError, TypeError):
            return datetime.now()

    def _extract_attachments(self, raw: Any) -> List[Dict[str, Any]]:
        if not raw or not isinstance(raw, list):
            return []
        result = []
        for a in raw:
            if not isinstance(a, dict):
                continue
            atype = a.get("type", "")
            payload = a.get("payload", {}) or {}
            parsed = {
                "type": atype,
                "url": payload.get("url", ""),
                "token": payload.get("token", ""),
            }
            if atype == "file":
                parsed["filename"] = a.get("filename", "") or payload.get("filename", "")
                parsed["size"] = a.get("size", 0) or payload.get("size", 0)
            result.append(parsed)
        return result


def update_timestamp(msg: dict) -> Any:
    return msg.get("timestamp", 0)


# ── Plugin registration ─────────────────────────────────────────────────

def check_requirements() -> bool:
    try:
        import aiohttp
        return True
    except ImportError:
        return False


def validate_config(config: Any) -> bool:
    extra = getattr(config, "extra", {}) or {}
    return bool((extra.get("token") or os.getenv("MAX_BOT_TOKEN", "")).strip())


def is_connected(config: Any) -> bool:
    return validate_config(config)


def _env_enablement() -> Optional[dict]:
    token = os.getenv("MAX_BOT_TOKEN", "").strip()
    if not token:
        return None
    seed: dict = {"token": token}
    for key in ("bot_id", "owner_id", "dm_policy", "group_policy"):
        val = os.getenv(f"MAX_{key.upper()}", "").strip()
        if val:
            seed[key] = val
    return seed


def interactive_setup() -> None:
    try:
        from hermes_cli.setup import prompt, prompt_yes_no, print_header, print_info, print_success
    except ImportError:
        print("MAX setup: hermes_cli not available. Set MAX_BOT_TOKEN env var manually.")
        return

    print_header("MAX Messenger")
    existing = os.getenv("MAX_BOT_TOKEN", "")
    if existing:
        print_info(f"MAX: already configured (token: ...{existing[-8:]})")
        if not prompt_yes_no("Reconfigure?", False):
            return

    token = prompt("Bot token (from MasterBot /newbot)", default=existing).strip()
    if not token:
        return
    os.environ["MAX_BOT_TOKEN"] = token

    owner = prompt("Owner MAX user_id", default=os.getenv("MAX_OWNER_ID", "")).strip()
    if owner:
        os.environ["MAX_OWNER_ID"] = owner

    dm = prompt("DM policy (allowlist/open/pairing)", default="allowlist").strip()
    os.environ["MAX_DM_POLICY"] = dm or "allowlist"

    print_success("MAX configuration saved to env vars.")


async def _standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    **kwargs: Any,
) -> Dict[str, Any]:
    extra = getattr(pconfig, "extra", {}) or {}
    token = os.getenv("MAX_BOT_TOKEN") or extra.get("token", "")
    if not token:
        return {"error": "MAX_BOT_TOKEN not configured"}

    body = {"text": message, "format": "markdown"}
    headers = {"Authorization": token, "Content-Type": "application/json"}
    params = {"chat_id": strip_max_prefix(chat_id)}

    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{MAX_API_BASE}/messages",
            params=params,
            json=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status == 200:
                result = await resp.json()
                return {"success": True, "message_id": str(result.get("message_id", ""))}
            return {"error": f"HTTP {resp.status}"}


def register(ctx: Any) -> None:
    ctx.register_platform(
        name="max",
        label="MAX Messenger",
        adapter_factory=lambda cfg: MAXAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["MAX_BOT_TOKEN"],
        install_hint="aiohttp (already available in container)",
        setup_fn=interactive_setup,
        env_enablement_fn=_env_enablement,
        standalone_sender_fn=_standalone_send,
        allowed_users_env="MAX_OWNER_ID",
        allow_all_env="MAX_ALLOW_ALL",
        max_message_length=MAX_MESSAGE_LIMIT,
        emoji="\U0001f4ac",
        pii_safe=True,
        allow_update_command=True,
        platform_hint=(
            "You are chatting via MAX Messenger (max.ru). "
            "MAX supports Markdown formatting — use **bold**, *italic*, monospace.\n"
            "Messages are auto-split if longer than 4000 characters.\n"
            "You can receive and view images and files sent by users.\n"
            "When the user asks to draw/create/generate an image, call the "
            "image_generate tool.\n"
            "Be concise and helpful."
        ),
    )

    # Override the FAL-based image_generate tool with qwen-image (DashScope).
    try:
        from .qwen_image import (
            check_qwen_image_requirements,
            qwen_image_generate_handler,
            qwen_image_tool_description,
            qwen_image_tool_schema,
        )

        ctx.register_tool(
            name="image_generate",
            toolset="image_gen",
            schema=qwen_image_tool_schema(),
            handler=qwen_image_generate_handler,
            check_fn=check_qwen_image_requirements,
            is_async=True,
            override=True,
            emoji="\U0001f3a8",
            description=qwen_image_tool_description(),
        )
        logger.info("MAX plugin: overrode image_generate with qwen-image (DashScope)")
    except Exception as e:
        logger.warning("MAX plugin: failed to register qwen-image tool: %s", e)
