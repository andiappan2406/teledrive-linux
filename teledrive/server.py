"""FastAPI application: REST API, Telegram login wizard, streaming, WebDAV, and static UI."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import subprocess
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .config import ConfigManager
from .db import DriveDB, normalize_path
from .engine import DriveEngine, DriveLockedError, IntegrityError
from .storage import StorageBackend, Telegram2FARequired, TelethonBackend
from .webdav import create_webdav_router

log = logging.getLogger("teledrive.server")
STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


class CredentialsBody(BaseModel):
    api_id: int
    api_hash: str
    phone: str = ""


class SendCodeBody(BaseModel):
    phone: str


class SignInBody(BaseModel):
    phone: str
    code: str
    password: str | None = None


class PasswordBody(BaseModel):
    password: str


class ChannelSelectBody(BaseModel):
    channel_id: int
    title: str = ""


class ChannelCreateBody(BaseModel):
    title: str
    about: str = ""


class FolderCreateBody(BaseModel):
    path: str


class RenameMoveBody(BaseModel):
    old_path: str
    new_path: str


class EncryptionBody(BaseModel):
    enabled: bool
    passphrase: str = ""


class UnlockBody(BaseModel):
    passphrase: str
    remember: bool = False


class SettingsBody(BaseModel):
    chunk_size_mb: float | None = None
    auto_sync_manifest: bool | None = None
    max_cache_mb: int | None = None
    trash_retention_days: int | None = None


def create_app(
    config_manager: ConfigManager | None = None,
    backend_override: StorageBackend | None = None,
) -> FastAPI:
    cfg_mgr = config_manager or ConfigManager()
    db = DriveDB(cfg_mgr.db_path, backup_dir=cfg_mgr.backup_dir)

    backend: StorageBackend | None = backend_override
    if backend is None and cfg_mgr.config.api_id and cfg_mgr.config.api_hash:
        try:
            backend = TelethonBackend(
                api_id=cfg_mgr.config.api_id,
                api_hash=cfg_mgr.config.api_hash,
                session_path=cfg_mgr.session_path,
                channel_id=cfg_mgr.config.channel_id,
            )
        except Exception as exc:
            log.warning("Could not initialize Telethon backend on startup: %s", exc)

    engine = DriveEngine(cfg_mgr, db, backend)
    if engine.try_auto_unlock():
        log.info("Vault auto-unlocked using local key on this device.")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop_event = asyncio.Event()

        async def _keepalive_loop() -> None:
            while not stop_event.is_set():
                b = _app.state.engine.backend
                if isinstance(b, TelethonBackend):
                    try:
                        if not b.client.is_connected():
                            log.info("Telegram disconnected — auto-reconnecting...")
                            await b.connect()
                    except Exception as exc:
                        log.warning("Keepalive reconnect failed (will retry): %s", exc)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    continue

        task = asyncio.create_task(_keepalive_loop())
        try:
            yield
        finally:
            stop_event.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="TeleDrive Linux", version=__version__, lifespan=lifespan)
    app.state.cfg_mgr = cfg_mgr
    app.state.db = db
    app.state.engine = engine

    def get_engine() -> DriveEngine:
        return app.state.engine

    def get_real_backend() -> TelethonBackend:
        b = app.state.engine.backend
        if not isinstance(b, TelethonBackend):
            raise HTTPException(
                status_code=400,
                detail="Telegram API credentials are not configured yet.",
            )
        return b

    # Mount WebDAV router for native Linux file manager mounting
    app.include_router(create_webdav_router(get_engine))

    # Static assets
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    # ------------------------------------------------------------------
    # Status & Auth Wizard
    # ------------------------------------------------------------------

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        eng = get_engine()
        authorized = False
        user = None
        if eng.backend is not None:
            try:
                authorized = await eng.backend.is_authorized()
                if authorized and isinstance(eng.backend, TelethonBackend):
                    user = await eng.backend.get_me()
            except Exception as exc:
                log.debug("Auth check error: %s", exc)
        stats = eng.db.get_stats()
        stats["cache_bytes"] = eng.get_cache_size()
        return {
            "version": __version__,
            "config": cfg_mgr.config.to_public_dict(),
            "authorized": authorized,
            "user": user,
            "unlocked": eng.is_unlocked,
            "auto_unlock_enabled": eng.auto_unlock_enabled,
            "stats": stats,
            "data_dir": str(cfg_mgr.data_dir),
        }

    @app.post("/api/auth/credentials")
    async def save_credentials(body: CredentialsBody) -> dict[str, Any]:
        if not body.api_id or not body.api_hash.strip():
            raise HTTPException(status_code=400, detail="API ID and API Hash are required.")
        cfg_mgr.config.api_id = int(body.api_id)
        cfg_mgr.config.api_hash = body.api_hash.strip()
        if body.phone:
            cfg_mgr.config.phone = body.phone.strip()
        cfg_mgr.save()

        new_backend = TelethonBackend(
            api_id=cfg_mgr.config.api_id,
            api_hash=cfg_mgr.config.api_hash,
            session_path=cfg_mgr.session_path,
            channel_id=cfg_mgr.config.channel_id,
        )
        await new_backend.connect()
        app.state.engine.backend = new_backend
        return {"ok": True, "config": cfg_mgr.config.to_public_dict()}

    @app.post("/api/auth/send-code")
    async def send_code(body: SendCodeBody) -> dict[str, Any]:
        tb = get_real_backend()
        phone = body.phone.strip()
        if not phone:
            raise HTTPException(status_code=400, detail="Phone number is required (e.g. +919876543210).")
        try:
            await tb.send_login_code(phone)
            cfg_mgr.config.phone = phone
            cfg_mgr.save()
            return {"ok": True, "message": f"Verification code sent to {phone}."}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/auth/sign-in")
    async def sign_in(body: SignInBody) -> dict[str, Any]:
        tb = get_real_backend()
        try:
            user = await tb.sign_in(body.phone.strip(), body.code.strip(), body.password)
            return {"ok": True, "user": user}
        except Telegram2FARequired:
            return JSONResponse(status_code=202, content={"ok": False, "requires_2fa": True})
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/auth/password")
    async def sign_in_password(body: PasswordBody) -> dict[str, Any]:
        tb = get_real_backend()
        try:
            user = await tb.sign_in_password(body.password)
            return {"ok": True, "user": user}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ------------------------------------------------------------------
    # Channels
    # ------------------------------------------------------------------

    @app.get("/api/channels")
    async def list_channels() -> dict[str, Any]:
        eng = get_engine()
        if eng.backend is None:
            raise HTTPException(status_code=400, detail="Configure Telegram API credentials first.")
        try:
            channels = await eng.backend.list_channels()
            return {"channels": channels}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/channels/select")
    async def select_channel(body: ChannelSelectBody) -> dict[str, Any]:
        eng = get_engine()
        cfg_mgr.config.channel_id = int(body.channel_id)
        cfg_mgr.config.channel_title = body.title
        cfg_mgr.save()
        if isinstance(eng.backend, TelethonBackend):
            eng.backend.set_channel(body.channel_id)
        return {"ok": True, "config": cfg_mgr.config.to_public_dict()}

    @app.post("/api/channels/create")
    async def create_channel(body: ChannelCreateBody) -> dict[str, Any]:
        eng = get_engine()
        if eng.backend is None:
            raise HTTPException(status_code=400, detail="Configure Telegram API credentials first.")
        title = body.title.strip() or "TeleDrive Linux Vault"
        try:
            ch = await eng.backend.create_private_channel(title, body.about)
            cfg_mgr.config.channel_id = int(ch["id"])
            cfg_mgr.config.channel_title = ch["title"]
            cfg_mgr.save()
            return {"ok": True, "channel": ch}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ------------------------------------------------------------------
    # Encryption & Settings
    # ------------------------------------------------------------------

    @app.post("/api/encryption/configure")
    async def configure_encryption(body: EncryptionBody) -> dict[str, Any]:
        eng = get_engine()
        try:
            eng.configure_encryption(body.passphrase, enabled=body.enabled)
            return {"ok": True, "encryption_enabled": eng.encryption_enabled, "unlocked": eng.is_unlocked}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/encryption/unlock")
    async def unlock_vault(body: UnlockBody) -> dict[str, Any]:
        eng = get_engine()
        try:
            eng.unlock(body.passphrase, remember=body.remember)
            return {
                "ok": True,
                "unlocked": True,
                "auto_unlock_enabled": eng.auto_unlock_enabled,
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/encryption/forget")
    async def forget_auto_unlock() -> dict[str, Any]:
        eng = get_engine()
        eng.clear_auto_unlock()
        return {"ok": True, "auto_unlock_enabled": False}

    @app.post("/api/encryption/lock")
    async def lock_vault() -> dict[str, Any]:
        get_engine().lock()
        return {"ok": True, "unlocked": False}

    @app.post("/api/settings")
    async def update_settings(body: SettingsBody) -> dict[str, Any]:
        if body.chunk_size_mb is not None:
            mb = max(1.0, min(1500.0, float(body.chunk_size_mb)))
            cfg_mgr.config.chunk_size = int(mb * 1024 * 1024)
        if body.auto_sync_manifest is not None:
            cfg_mgr.config.auto_sync_manifest = bool(body.auto_sync_manifest)
        if body.max_cache_mb is not None:
            cfg_mgr.config.max_cache_mb = max(64, int(body.max_cache_mb))
        if body.trash_retention_days is not None:
            cfg_mgr.config.trash_retention_days = max(1, int(body.trash_retention_days))
        cfg_mgr.save()
        return {"ok": True, "config": cfg_mgr.config.to_public_dict()}

    # ------------------------------------------------------------------
    # Files & Folders
    # ------------------------------------------------------------------

    @app.get("/api/files")
    async def list_files(path: str = Query("/")) -> dict[str, Any]:
        norm = normalize_path(path)
        eng = get_engine()
        if not eng.db.get_folder_by_path(norm):
            raise HTTPException(status_code=404, detail=f"Folder not found: {norm}")
        folders, files = eng.db.list_folder(norm)
        return {"path": norm, "folders": folders, "files": files}

    @app.get("/api/search")
    async def search(q: str = Query("")) -> dict[str, Any]:
        eng = get_engine()
        if not q.strip():
            return {"query": q, "folders": [], "files": []}
        folders, files = eng.db.search_items(q)
        return {"query": q, "folders": folders, "files": files}

    @app.post("/api/folders")
    async def create_folder(body: FolderCreateBody) -> dict[str, Any]:
        folder = get_engine().db.ensure_folder(body.path)
        return {"ok": True, "folder": folder}

    @app.post("/api/folders/rename")
    async def rename_folder(body: RenameMoveBody) -> dict[str, Any]:
        try:
            folder = get_engine().db.rename_or_move_folder(body.old_path, body.new_path)
            return {"ok": True, "folder": folder}
        except (FileNotFoundError, FileExistsError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/folders")
    async def delete_folder(path: str = Query(...)) -> dict[str, Any]:
        try:
            get_engine().db.trash_folder(path)
            return {"ok": True}
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/upload")
    async def upload_file(
        file: UploadFile = File(...),
        folder: str = Form("/"),
    ) -> dict[str, Any]:
        eng = get_engine()
        parent = normalize_path(folder)
        filename = Path(file.filename or "untitled").name
        vpath = normalize_path(f"{parent}/{filename}")
        mime = file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        try:
            rec = await eng.upload_stream(vpath, file.file, mime_type=mime)
            return {"ok": True, "file": rec}
        except DriveLockedError as exc:
            raise HTTPException(status_code=423, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.get("/api/download/{file_id}")
    async def download_file(
        file_id: str,
        request: Request,
        inline: bool = Query(False),
    ) -> Response:
        eng = get_engine()
        rec = eng.db.get_file_by_id(file_id)
        if not rec:
            raise HTTPException(status_code=404, detail="File not found.")
        if rec.get("encrypted") and not eng.is_unlocked:
            raise HTTPException(status_code=423, detail="Vault is locked. Unlock it to download this file.")

        total = int(rec["size"])
        disp = "inline" if inline else "attachment"
        encoded_name = urllib.parse.quote(rec["name"])
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": f"{disp}; filename*=UTF-8''{encoded_name}",
            "ETag": f'"{rec["sha256"][:32]}"',
        }

        range_hdr = request.headers.get("Range")
        start = 0
        end = total - 1 if total > 0 else 0
        status_code = 200
        if range_hdr and range_hdr.startswith("bytes=") and total > 0:
            spec = range_hdr.split("=", 1)[1].split(",")[0].strip()
            s_part, e_part = spec.split("-", 1)
            if s_part:
                start = int(s_part)
            if e_part:
                end = min(int(e_part), total - 1)
            if start < 0 or start > end or start >= total:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
            status_code = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"

        headers["Content-Length"] = str((end - start + 1) if total > 0 else 0)
        return StreamingResponse(
            eng.iter_file_range(rec, start=start, end=end),
            status_code=status_code,
            media_type=rec["mime_type"],
            headers=headers,
        )

    @app.post("/api/files/rename")
    async def rename_file(body: RenameMoveBody) -> dict[str, Any]:
        try:
            rec = get_engine().db.rename_or_move_file(body.old_path, body.new_path)
            return {"ok": True, "file": rec}
        except (FileNotFoundError, FileExistsError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/files/{file_id}")
    async def trash_file(file_id: str) -> dict[str, Any]:
        eng = get_engine()
        if not eng.db.get_file_by_id(file_id):
            raise HTTPException(status_code=404, detail="File not found.")
        eng.db.trash_file(file_id)
        return {"ok": True}

    @app.post("/api/files/{file_id}/verify")
    async def verify_file(file_id: str) -> dict[str, Any]:
        try:
            return await get_engine().verify_file_integrity(file_id)
        except DriveLockedError as exc:
            raise HTTPException(status_code=423, detail=str(exc))
        except (FileNotFoundError, IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ------------------------------------------------------------------
    # Trash & Recovery
    # ------------------------------------------------------------------

    @app.get("/api/trash")
    async def list_trash() -> dict[str, Any]:
        folders, files = get_engine().db.list_trash()
        return {"folders": folders, "files": files}

    @app.post("/api/trash/restore/file/{file_id}")
    async def restore_file(file_id: str) -> dict[str, Any]:
        try:
            rec = get_engine().db.restore_file(file_id)
            return {"ok": True, "file": rec}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/trash/restore/folder/{folder_id}")
    async def restore_folder(folder_id: str) -> dict[str, Any]:
        try:
            rec = get_engine().db.restore_folder(folder_id)
            return {"ok": True, "folder": rec}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/trash/purge/{file_id}")
    async def purge_file(file_id: str, delete_remote: bool = Query(True)) -> dict[str, Any]:
        eng = get_engine()
        if not eng.db.get_file_by_id(file_id):
            raise HTTPException(status_code=404, detail="File not found.")
        res = await eng.purge_file(file_id, delete_remote=delete_remote)
        return {"ok": True, **res}

    # ------------------------------------------------------------------
    # Backup, Disaster Recovery & Cache
    # ------------------------------------------------------------------

    @app.post("/api/backup/sync")
    async def backup_sync() -> dict[str, Any]:
        try:
            res = await get_engine().sync_manifest_to_telegram()
            return {"ok": True, **res}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/backup/recover")
    async def backup_recover(merge: bool = Query(False)) -> dict[str, Any]:
        try:
            res = await get_engine().recover_manifest_from_telegram(merge=merge)
            return {"ok": True, **res}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/backup/export")
    async def backup_export() -> Response:
        manifest = get_engine().db.export_manifest()
        raw = json.dumps(manifest, indent=2).encode("utf-8")
        return Response(
            content=raw,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="teledrive_manifest_backup.json"'},
        )

    @app.post("/api/backup/import")
    async def backup_import(file: UploadFile = File(...), merge: bool = Form(False)) -> dict[str, Any]:
        try:
            raw = await file.read()
            manifest = json.loads(raw.decode("utf-8"))
            stats = get_engine().db.import_manifest(manifest, merge=merge)
            return {"ok": True, **stats}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/cache/clear")
    async def clear_cache() -> dict[str, Any]:
        return {"ok": True, **get_engine().clear_cache()}

    @app.post("/api/mount/gio")
    async def mount_via_gio() -> dict[str, Any]:
        dav_url = f"dav://{cfg_mgr.config.host}:{cfg_mgr.config.port}/webdav/"
        match_key = f"{cfg_mgr.config.host}:{cfg_mgr.config.port}"
        try:
            # Return immediately if already mounted so UI never hangs
            listing = subprocess.run(["gio", "mount", "-l"], capture_output=True, text=True, timeout=5)
            if listing.returncode == 0 and match_key in listing.stdout:
                return {
                    "ok": True,
                    "url": dav_url,
                    "already_mounted": True,
                    "stdout": "Already mounted in your file manager.",
                    "stderr": "",
                }
            proc = subprocess.run(
                ["gio", "mount", dav_url],
                capture_output=True,
                text=True,
                timeout=15,
            )
            return {
                "ok": proc.returncode == 0,
                "url": dav_url,
                "already_mounted": False,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except Exception as exc:
            return {"ok": False, "url": dav_url, "stderr": str(exc)}

    return app
