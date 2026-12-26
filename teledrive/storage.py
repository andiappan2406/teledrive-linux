"""Storage backend abstraction: Telethon MTProto + in-memory mock for testing."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

log = logging.getLogger("teledrive.storage")

MANIFEST_TAG = "#TELEDRIVE_MANIFEST_V1"


class TelegramAuthRequired(RuntimeError):
    pass


class Telegram2FARequired(RuntimeError):
    pass


class StorageBackend(ABC):
    """Abstract interface over a Telegram private channel storage backend."""

    @abstractmethod
    async def is_connected(self) -> bool: ...

    @abstractmethod
    async def is_authorized(self) -> bool: ...

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def disconnect(self) -> None: ...

    @abstractmethod
    async def upload_bytes(self, filename: str, data: bytes, caption: str = "") -> int:
        """Upload raw bytes as a document and return its Telegram message_id."""

    @abstractmethod
    async def download_bytes(self, message_id: int) -> bytes:
        """Download document bytes for the given message_id."""

    @abstractmethod
    async def delete_messages(self, message_ids: list[int]) -> None:
        """Delete messages from the storage channel."""

    @abstractmethod
    async def find_latest_manifest_message(self) -> tuple[int, bytes] | None:
        """Find the latest manifest backup message in the channel."""

    @abstractmethod
    async def list_channels(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def create_private_channel(self, title: str, about: str = "") -> dict[str, Any]: ...


class MockTelegramBackend(StorageBackend):
    """In-memory mock Telegram backend for fast, safe automated testing."""

    def __init__(self) -> None:
        self._next_id = 1
        self._messages: dict[int, dict[str, Any]] = {}
        self._connected = True
        self._authorized = True
        self.channels: list[dict[str, Any]] = [
            {"id": 1001, "title": "TeleDrive Vault (Mock)", "username": None}
        ]
        self.active_channel_id: int | None = 1001

    async def is_connected(self) -> bool:
        return self._connected

    async def is_authorized(self) -> bool:
        return self._authorized

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def upload_bytes(self, filename: str, data: bytes, caption: str = "") -> int:
        msg_id = self._next_id
        self._next_id += 1
        self._messages[msg_id] = {
            "id": msg_id,
            "filename": filename,
            "data": bytes(data),
            "caption": caption,
        }
        return msg_id

    async def download_bytes(self, message_id: int) -> bytes:
        msg = self._messages.get(message_id)
        if not msg:
            raise FileNotFoundError(f"Message {message_id} not found in mock Telegram channel.")
        return bytes(msg["data"])

    async def delete_messages(self, message_ids: list[int]) -> None:
        for mid in message_ids:
            self._messages.pop(mid, None)

    async def find_latest_manifest_message(self) -> tuple[int, bytes] | None:
        candidates = [
            m for m in self._messages.values() if MANIFEST_TAG in (m.get("caption") or "")
        ]
        if not candidates:
            return None
        latest = max(candidates, key=lambda x: x["id"])
        return latest["id"], bytes(latest["data"])

    async def list_channels(self) -> list[dict[str, Any]]:
        return list(self.channels)

    async def create_private_channel(self, title: str, about: str = "") -> dict[str, Any]:
        cid = 1000 + len(self.channels) + 1
        ch = {"id": cid, "title": title, "username": None}
        self.channels.append(ch)
        self.active_channel_id = cid
        return ch


class TelethonBackend(StorageBackend):
    """Real Telegram MTProto backend powered by Telethon with FloodWait backoff."""

    def __init__(self, api_id: int, api_hash: str, session_path: Path, channel_id: int | None = None) -> None:
        from telethon import TelegramClient

        self.api_id = int(api_id)
        self.api_hash = str(api_hash)
        self.session_path = Path(session_path)
        self.channel_id = channel_id
        self.client = TelegramClient(
            str(self.session_path),
            self.api_id,
            self.api_hash,
            connection_retries=-1,
            retry_delay=3,
            auto_reconnect=True,
            timeout=15,
        )
        self._entity_cache: Any = None
        self._pending_phone: str | None = None
        self._pending_phone_hash: str | None = None

    async def _with_retry(self, coro_factory, max_retries: int = 5):
        from telethon.errors import FloodWaitError

        for attempt in range(max_retries):
            try:
                if not self.client.is_connected():
                    await self.client.connect()
                return await coro_factory()
            except FloodWaitError as exc:
                wait_s = int(getattr(exc, "seconds", 5)) + 1
                log.warning("Telegram FloodWait: sleeping %ds (attempt %d/%d)", wait_s, attempt + 1, max_retries)
                await asyncio.sleep(wait_s)
            except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
                if attempt >= max_retries - 1:
                    raise
                delay = min(2**attempt, 16)
                log.warning("Transient network error (%s), reconnecting in %ds...", exc, delay)
                await asyncio.sleep(delay)
                try:
                    await self.client.connect()
                except Exception:
                    pass
        raise RuntimeError("Exceeded maximum Telegram retry attempts.")

    async def is_connected(self) -> bool:
        return bool(self.client.is_connected())

    async def is_authorized(self) -> bool:
        if not self.client.is_connected():
            await self.client.connect()
        return bool(await self.client.is_user_authorized())

    async def connect(self) -> None:
        if not self.client.is_connected():
            await self.client.connect()

    async def disconnect(self) -> None:
        if self.client.is_connected():
            await self.client.disconnect()

    async def send_login_code(self, phone: str) -> str:
        await self.connect()
        res = await self.client.send_code_request(phone)
        self._pending_phone = phone
        self._pending_phone_hash = res.phone_code_hash
        return res.phone_code_hash

    async def sign_in(self, phone: str, code: str, password: str | None = None) -> dict[str, Any]:
        from telethon.errors import SessionPasswordNeededError

        clean_code = "".join(ch for ch in (code or "") if ch.isdigit())
        await self.connect()
        try:
            await self.client.sign_in(
                phone=phone,
                code=clean_code,
                phone_code_hash=self._pending_phone_hash,
            )
        except SessionPasswordNeededError:
            if not password:
                raise Telegram2FARequired("Two-factor authentication password is required.")
            await self.client.sign_in(password=password)
        me = await self.client.get_me()
        return {
            "id": me.id,
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "username": me.username or "",
            "phone": me.phone or phone,
        }

    async def sign_in_password(self, password: str) -> dict[str, Any]:
        await self.connect()
        await self.client.sign_in(password=password)
        me = await self.client.get_me()
        return {
            "id": me.id,
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "username": me.username or "",
            "phone": me.phone or "",
        }

    async def get_me(self) -> dict[str, Any] | None:
        if not await self.is_authorized():
            return None
        me = await self.client.get_me()
        return {
            "id": me.id,
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "username": me.username or "",
            "phone": me.phone or "",
        }

    def set_channel(self, channel_id: int) -> None:
        self.channel_id = int(channel_id)
        self._entity_cache = None

    async def _get_entity(self):
        if self.channel_id is None:
            raise RuntimeError("No storage channel selected. Please pick or create a private channel first.")
        if self._entity_cache is None:
            await self.connect()
            self._entity_cache = await self.client.get_entity(self.channel_id)
        return self._entity_cache

    async def list_channels(self) -> list[dict[str, Any]]:
        await self.connect()
        if not await self.client.is_user_authorized():
            raise TelegramAuthRequired("Not logged in to Telegram.")
        channels: list[dict[str, Any]] = []
        async for dialog in self.client.iter_dialogs():
            if dialog.is_channel:
                channels.append(
                    {
                        "id": dialog.entity.id,
                        "title": dialog.title,
                        "username": getattr(dialog.entity, "username", None),
                    }
                )
        return channels

    async def create_private_channel(self, title: str, about: str = "") -> dict[str, Any]:
        from telethon.tl.functions.channels import CreateChannelRequest

        await self.connect()
        if not await self.client.is_user_authorized():
            raise TelegramAuthRequired("Not logged in to Telegram.")
        result = await self.client(
            CreateChannelRequest(
                title=title,
                about=about or "TeleDrive Linux encrypted cloud storage vault.",
                megagroup=False,
            )
        )
        chat = result.chats[0]
        self.set_channel(chat.id)
        return {"id": chat.id, "title": chat.title, "username": getattr(chat, "username", None)}

    async def upload_bytes(self, filename: str, data: bytes, caption: str = "") -> int:
        entity = await self._get_entity()

        async def _do():
            buf = io.BytesIO(data)
            buf.name = filename
            msg = await self.client.send_file(
                entity,
                buf,
                caption=caption,
                force_document=True,
                supports_streaming=False,
            )
            return int(msg.id)

        return await self._with_retry(_do)

    async def download_bytes(self, message_id: int) -> bytes:
        entity = await self._get_entity()

        async def _do():
            msg = await self.client.get_messages(entity, ids=int(message_id))
            if not msg or not msg.media:
                raise FileNotFoundError(f"Telegram message {message_id} not found or has no media.")
            buf = io.BytesIO()
            await self.client.download_media(msg, file=buf)
            return buf.getvalue()

        return await self._with_retry(_do)

    async def delete_messages(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        entity = await self._get_entity()

        async def _do():
            await self.client.delete_messages(entity, message_ids)

        await self._with_retry(_do)

    async def find_latest_manifest_message(self) -> tuple[int, bytes] | None:
        from .crypto import MAGIC

        entity = await self._get_entity()
        async for msg in self.client.iter_messages(entity, search=MANIFEST_TAG, limit=20):
            if msg and msg.media and MANIFEST_TAG in (msg.message or ""):
                buf = io.BytesIO()
                await self.client.download_media(msg, file=buf)
                raw = buf.getvalue()
                if raw[: len(MAGIC)] == MAGIC:
                    return int(msg.id), raw
                parsed = json.loads(raw.decode("utf-8"))
                if parsed.get("manifest_version") == 1:
                    return int(msg.id), raw
        return None
