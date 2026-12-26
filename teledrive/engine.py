"""Core TeleDrive Engine: chunked atomic uploads, encryption, SHA-256 verification,
streaming downloads, LRU cache, trash, and Telegram-backed disaster recovery.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import AsyncIterator, BinaryIO

from .config import ConfigManager
from .crypto import (
    MAGIC,
    decrypt_chunk,
    derive_key,
    encrypt_chunk,
    generate_salt_b64,
    pack_metadata_aad,
    sha256_hex,
)

MANIFEST_AAD = b"teledrive-manifest-v1"
from .db import DriveDB, normalize_path, split_parent_name
from .storage import MANIFEST_TAG, StorageBackend

log = logging.getLogger("teledrive.engine")


class DriveLockedError(RuntimeError):
    """Raised when encrypted files are accessed without unlocking the passphrase."""


class IntegrityError(RuntimeError):
    """Raised when a downloaded chunk or file fails SHA-256 verification."""


class DriveEngine:
    """High-level virtual cloud drive engine backed by SQLite + Telegram."""

    def __init__(
        self,
        config_manager: ConfigManager,
        db: DriveDB,
        backend: StorageBackend | None = None,
    ) -> None:
        self.cfg_mgr = config_manager
        self.db = db
        self.backend = backend
        self._enc_key: bytes | None = None
        self._manifest_lock = asyncio.Lock()
        self.cache_dir: Path = self.cfg_mgr.cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Encryption key management
    # ------------------------------------------------------------------

    @property
    def encryption_enabled(self) -> bool:
        return bool(self.cfg_mgr.config.encryption_enabled)

    @property
    def is_unlocked(self) -> bool:
        return (not self.encryption_enabled) or (self._enc_key is not None)

    def configure_encryption(self, passphrase: str, enabled: bool = True) -> None:
        if enabled:
            if len(passphrase) < 6:
                raise ValueError("Encryption passphrase must be at least 6 characters.")
            salt = self.cfg_mgr.config.encryption_salt_b64 or generate_salt_b64()
            key = derive_key(passphrase, salt)
            self.cfg_mgr.config.encryption_enabled = True
            self.cfg_mgr.config.encryption_salt_b64 = salt
            self.cfg_mgr.save()
            self._enc_key = key
        else:
            self.cfg_mgr.config.encryption_enabled = False
            self.cfg_mgr.save()
            self._enc_key = None

    @property
    def auto_unlock_path(self) -> Path:
        return self.cfg_mgr.data_dir / ".unlock_key"

    @property
    def auto_unlock_enabled(self) -> bool:
        return self.encryption_enabled and self.auto_unlock_path.exists()

    def save_auto_unlock(self) -> None:
        """Persist derived AES key locally (chmod 0600) so this PC auto-unlocks on boot."""
        import base64

        key = self._require_key()
        tmp = self.auto_unlock_path.with_suffix(".tmp")
        tmp.write_text(base64.b64encode(key).decode("ascii"), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.auto_unlock_path)

    def clear_auto_unlock(self) -> None:
        try:
            self.auto_unlock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def try_auto_unlock(self) -> bool:
        """Attempt to auto-unlock from local .unlock_key on startup."""
        import base64

        if not self.encryption_enabled or not self.auto_unlock_path.exists():
            return False
        try:
            raw = base64.b64decode(self.auto_unlock_path.read_text(encoding="utf-8").strip())
            if len(raw) == 32:
                self._enc_key = raw
                return True
        except Exception as exc:
            log.warning("Could not load local auto-unlock key: %s", exc)
        return False

    def unlock(self, passphrase: str, remember: bool = False) -> None:
        salt = self.cfg_mgr.config.encryption_salt_b64
        if not salt:
            raise ValueError("Encryption is not initialized with a salt.")
        self._enc_key = derive_key(passphrase, salt)
        if remember:
            self.save_auto_unlock()

    def lock(self) -> None:
        self._enc_key = None

    def _require_key(self) -> bytes:
        if self._enc_key is None:
            raise DriveLockedError("Vault is locked. Enter your encryption passphrase to continue.")
        return self._enc_key

    def _require_backend(self) -> StorageBackend:
        if self.backend is None:
            raise RuntimeError("Telegram backend is not configured yet. Complete setup first.")
        return self.backend

    # ------------------------------------------------------------------
    # Chunk cache helpers
    # ------------------------------------------------------------------

    def _chunk_cache_path(self, file_id: str, chunk_index: int) -> Path:
        return self.cache_dir / f"{file_id}_{chunk_index}.chunk"

    def _evict_cache_if_needed(self) -> None:
        max_bytes = max(64, int(self.cfg_mgr.config.max_cache_mb)) * 1024 * 1024
        files = []
        total = 0
        for p in self.cache_dir.glob("*.chunk"):
            try:
                st = p.stat()
                total += st.st_size
                files.append((st.st_atime, st.st_size, p))
            except OSError:
                continue
        if total <= max_bytes:
            return
        files.sort(key=lambda x: x[0])
        for _, size, p in files:
            try:
                p.unlink()
                total -= size
            except OSError:
                pass
            if total <= int(max_bytes * 0.8):
                break

    def clear_cache(self) -> dict[str, int]:
        removed = 0
        freed = 0
        for p in self.cache_dir.glob("*.chunk"):
            try:
                freed += p.stat().st_size
                p.unlink()
                removed += 1
            except OSError:
                pass
        return {"removed_chunks": removed, "freed_bytes": freed}

    def get_cache_size(self) -> int:
        total = 0
        for p in self.cache_dir.glob("*.chunk"):
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    # ------------------------------------------------------------------
    # Uploads (Atomic + Chunked + SHA-256 + Optional AES-256-GCM)
    # ------------------------------------------------------------------

    async def upload_stream(
        self,
        virtual_path: str,
        stream: BinaryIO,
        mime_type: str | None = None,
        sync_manifest: bool | None = None,
    ) -> dict:
        backend = self._require_backend()
        norm_path = normalize_path(virtual_path)
        parent_path, filename = split_parent_name(norm_path)
        if not filename:
            raise ValueError("Upload path must include a filename.")

        encrypt = self.encryption_enabled
        key = self._require_key() if encrypt else None

        folder = self.db.ensure_folder(parent_path)
        chunk_size = max(64 * 1024, int(self.cfg_mgr.config.chunk_size))
        file_id = str(uuid.uuid4())
        guessed_mime = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

        # If a committed file already exists at this path, soft-trash it first (zero data loss!)
        existing = self.db.get_file_by_path(norm_path)
        if existing:
            # Rename old version into Trash path with timestamp to satisfy UNIQUE(path)
            trashed_path = f"/.trash/{int(time.time())}_{existing['id'][:8]}_{existing['name']}"
            with self.db._lock:
                self.db._conn.execute(
                    "UPDATE files SET path = ?, is_trashed = 1, trashed_at = ?, updated_at = ? WHERE id = ?",
                    (trashed_path, time.time(), time.time(), existing["id"]),
                )
                self.db._conn.commit()

        self.db.create_file_record(
            file_id=file_id,
            folder_id=folder["id"],
            name=filename,
            path=norm_path,
            size=0,
            mime_type=guessed_mime,
            sha256="",
            chunk_size=chunk_size,
            chunk_count=0,
            encrypted=encrypt,
            status="UPLOADING",
        )

        whole_hasher = hashlib.sha256()
        total_size = 0
        chunk_index = 0
        uploaded_msg_ids: list[int] = []

        try:
            while True:
                raw_chunk = stream.read(chunk_size)
                if not raw_chunk and chunk_index > 0:
                    break
                if not raw_chunk and chunk_index == 0:
                    # Handle 0-byte empty files cleanly
                    raw_chunk = b""

                plain_size = len(raw_chunk)
                total_size += plain_size
                whole_hasher.update(raw_chunk)
                plain_sha = sha256_hex(raw_chunk)

                if encrypt and key is not None:
                    aad = pack_metadata_aad(file_id, chunk_index)
                    payload = encrypt_chunk(raw_chunk, key, aad=aad)
                else:
                    payload = raw_chunk

                stored_sha = sha256_hex(payload)
                remote_name = f"td_{file_id[:8]}_{chunk_index:04d}.bin"
                caption = json.dumps(
                    {
                        "app": "teledrive",
                        "v": 1,
                        "fid": file_id,
                        "idx": chunk_index,
                        "enc": int(encrypt),
                        "ps": plain_size,
                        "sha": plain_sha[:16],
                    }
                )
                msg_id = await backend.upload_bytes(remote_name, payload, caption=caption)
                uploaded_msg_ids.append(msg_id)
                self.db.add_chunk(
                    file_id=file_id,
                    chunk_index=chunk_index,
                    message_id=msg_id,
                    plain_size=plain_size,
                    stored_size=len(payload),
                    sha256_plain=plain_sha,
                    sha256_stored=stored_sha,
                )
                chunk_index += 1
                if plain_size == 0 or plain_size < chunk_size:
                    break

            final_sha = whole_hasher.hexdigest()
            with self.db._lock:
                self.db._conn.execute(
                    "UPDATE files SET chunk_count = ?, size = ?, sha256 = ?, status = 'COMMITTED', updated_at = ? WHERE id = ?",
                    (chunk_index, total_size, final_sha, time.time(), file_id),
                )
                self.db._conn.commit()

            should_sync = self.cfg_mgr.config.auto_sync_manifest if sync_manifest is None else sync_manifest
            if should_sync:
                await self.sync_manifest_to_telegram()

            rec = self.db.get_file_by_id(file_id)
            assert rec is not None
            return rec
        except Exception:
            self.db.mark_file_failed(file_id)
            raise

    async def upload_bytes(self, virtual_path: str, data: bytes, mime_type: str | None = None) -> dict:
        import io

        return await self.upload_stream(virtual_path, io.BytesIO(data), mime_type=mime_type)

    # ------------------------------------------------------------------
    # Downloads (Chunk-cached + Decrypted + SHA-256 Verified + Range Streaming)
    # ------------------------------------------------------------------

    async def _fetch_chunk_plain(self, file_rec: dict, chunk_rec: dict) -> bytes:
        file_id = file_rec["id"]
        idx = int(chunk_rec["chunk_index"])
        is_enc = bool(file_rec["encrypted"])
        key = self._require_key() if is_enc else None

        cache_path = self._chunk_cache_path(file_id, idx)
        if cache_path.exists():
            cached = cache_path.read_bytes()
            if sha256_hex(cached) == chunk_rec["sha256_plain"]:
                return cached
            # Corrupt cache file: drop and re-fetch
            try:
                cache_path.unlink()
            except OSError:
                pass

        backend = self._require_backend()
        payload = await backend.download_bytes(int(chunk_rec["message_id"]))
        if sha256_hex(payload) != chunk_rec["sha256_stored"]:
            raise IntegrityError(
                f"Stored chunk checksum mismatch for {file_rec['name']} (chunk {idx})."
            )

        if is_enc and key is not None:
            aad = pack_metadata_aad(file_id, idx)
            plain = decrypt_chunk(payload, key, aad=aad)
        else:
            plain = payload

        if sha256_hex(plain) != chunk_rec["sha256_plain"]:
            raise IntegrityError(
                f"Decrypted chunk checksum mismatch for {file_rec['name']} (chunk {idx})."
            )

        try:
            cache_path.write_bytes(plain)
            self._evict_cache_if_needed()
        except OSError:
            pass
        return plain

    async def iter_file_range(
        self, file_rec: dict, start: int = 0, end: int | None = None
    ) -> AsyncIterator[bytes]:
        total = int(file_rec["size"])
        if total == 0:
            yield b""
            return
        if end is None or end >= total:
            end = total - 1
        if start < 0 or start > end:
            return

        chunks = self.db.get_chunks(file_rec["id"])
        if not chunks:
            raise IntegrityError(f"No chunks indexed for file {file_rec['name']}.")

        offset = 0
        for chunk in chunks:
            c_size = int(chunk["plain_size"])
            c_start = offset
            c_end = offset + c_size - 1
            offset += c_size
            if c_end < start:
                continue
            if c_start > end:
                break
            plain = await self._fetch_chunk_plain(file_rec, chunk)
            slice_start = max(0, start - c_start)
            slice_end = min(c_size, end - c_start + 1)
            yield plain[slice_start:slice_end]

    async def download_file_bytes(self, file_rec: dict) -> bytes:
        parts = []
        hasher = hashlib.sha256()
        async for data in self.iter_file_range(file_rec):
            parts.append(data)
            hasher.update(data)
        if file_rec.get("sha256") and hasher.hexdigest() != file_rec["sha256"]:
            raise IntegrityError(f"Full file SHA-256 verification failed for {file_rec['name']}.")
        return b"".join(parts)

    async def verify_file_integrity(self, file_id: str) -> dict:
        rec = self.db.get_file_by_id(file_id)
        if not rec:
            raise FileNotFoundError("File not found.")
        chunks = self.db.get_chunks(file_id)
        hasher = hashlib.sha256()
        total = 0
        for chunk in chunks:
            plain = await self._fetch_chunk_plain(rec, chunk)
            hasher.update(plain)
            total += len(plain)
        digest = hasher.hexdigest()
        ok = (digest == rec["sha256"]) and (total == int(rec["size"]))
        return {
            "file_id": file_id,
            "name": rec["name"],
            "path": rec["path"],
            "ok": ok,
            "expected_sha256": rec["sha256"],
            "actual_sha256": digest,
            "expected_size": int(rec["size"]),
            "actual_size": total,
            "chunks_verified": len(chunks),
        }

    # ------------------------------------------------------------------
    # Safe Deletion (Trash / Restore / Permanent Purge)
    # ------------------------------------------------------------------

    async def purge_file(self, file_id: str, delete_remote: bool = True) -> dict:
        msg_ids = self.db.delete_file_permanently(file_id)
        # Clear cached chunks
        for p in self.cache_dir.glob(f"{file_id}_*.chunk"):
            try:
                p.unlink()
            except OSError:
                pass
        if delete_remote and self.backend is not None and msg_ids:
            await self.backend.delete_messages(msg_ids)
        if self.cfg_mgr.config.auto_sync_manifest and self.backend is not None:
            await self.sync_manifest_to_telegram()
        return {"deleted_chunks": len(msg_ids)}

    # ------------------------------------------------------------------
    # Disaster Recovery: Manifest Backup & Restore via Telegram Channel
    # ------------------------------------------------------------------

    async def sync_manifest_to_telegram(self) -> dict:
        """Upload a portable snapshot of the full drive index to Telegram.

        When encryption is enabled and unlocked, the manifest itself is encrypted
        with AES-256-GCM so filenames, folder paths, and sizes stay hidden too.
        """
        backend = self._require_backend()
        async with self._manifest_lock:
            self.db.backup_sqlite()
            manifest = self.db.export_manifest()
            raw_json = json.dumps(manifest, separators=(",", ":")).encode("utf-8")
            ts = time.strftime("%Y%m%d_%H%M%S", time.gmtime())

            encrypted = self.encryption_enabled and (self._enc_key is not None)
            if encrypted:
                payload = encrypt_chunk(raw_json, self._require_key(), aad=MANIFEST_AAD)
                remote_name = f"teledrive_manifest_{ts}.bin"
                caption = f"{MANIFEST_TAG} ENC=1 SHA256={sha256_hex(payload)[:16]}"
                local_copy = self.cfg_mgr.backup_dir / "manifest.latest.enc"
            else:
                payload = raw_json
                remote_name = f"teledrive_manifest_{ts}.json"
                caption = (
                    f"{MANIFEST_TAG}\n"
                    f"Files: {len(manifest['files'])} | Folders: {len(manifest['folders'])} | "
                    f"SHA256: {sha256_hex(payload)[:16]}"
                )
                local_copy = self.cfg_mgr.backup_dir / "manifest.latest.json"

            msg_id = await backend.upload_bytes(remote_name, payload, caption=caption)
            self.db.set_meta("last_manifest_sync", str(time.time()))
            self.db.set_meta("manifest_message_id", str(msg_id))
            local_copy.write_bytes(payload)
            try:
                os.chmod(local_copy, 0o600)
            except OSError:
                pass
            return {
                "message_id": msg_id,
                "files": len(manifest["files"]),
                "folders": len(manifest["folders"]),
                "size_bytes": len(payload),
                "encrypted": encrypted,
            }

    async def recover_manifest_from_telegram(self, merge: bool = False) -> dict:
        """Rebuild local database from the latest manifest backup stored in Telegram."""
        backend = self._require_backend()
        found = await backend.find_latest_manifest_message()
        if not found:
            raise FileNotFoundError("No TeleDrive manifest backup found in the Telegram channel.")
        msg_id, raw = found
        if raw[: len(MAGIC)] == MAGIC:
            raw = decrypt_chunk(raw, self._require_key(), aad=MANIFEST_AAD)
        manifest = json.loads(raw.decode("utf-8"))
        stats = self.db.import_manifest(manifest, merge=merge)
        self.db.set_meta("last_manifest_sync", str(manifest.get("exported_at", time.time())))
        self.db.set_meta("manifest_message_id", str(msg_id))
        return {"message_id": msg_id, **stats}
