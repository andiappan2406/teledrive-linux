"""Comprehensive offline test suite for TeleDrive Linux."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from teledrive.config import ConfigManager
from teledrive.crypto import decrypt_chunk, derive_key, encrypt_chunk, generate_salt_b64, pack_metadata_aad
from teledrive.db import DriveDB
from teledrive.engine import DriveEngine, DriveLockedError, IntegrityError
from teledrive.server import create_app
from teledrive.storage import MockTelegramBackend


def _make_env(tmp_path: Path):
    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg_mgr.config.chunk_size = 64 * 1024  # 64 KB for multi-chunk tests
    cfg_mgr.config.auto_sync_manifest = True
    cfg_mgr.save()
    db = DriveDB(cfg_mgr.db_path, backup_dir=cfg_mgr.backup_dir)
    backend = MockTelegramBackend()
    engine = DriveEngine(cfg_mgr, db, backend)
    return cfg_mgr, db, backend, engine


def test_crypto_roundtrip_and_aad():
    salt = generate_salt_b64()
    key = derive_key("super-secret-pass", salt)
    aad = pack_metadata_aad("file-123", 0)
    plaintext = b"Hello Telegram Vault! " * 100
    enc = encrypt_chunk(plaintext, key, aad=aad)
    assert enc != plaintext
    assert decrypt_chunk(enc, key, aad=aad) == plaintext

    # Wrong AAD (swap attack) must fail
    with pytest.raises(Exception):
        decrypt_chunk(enc, key, aad=pack_metadata_aad("file-123", 1))

    # Wrong key must fail
    wrong_key = derive_key("wrong-pass", salt)
    with pytest.raises(Exception):
        decrypt_chunk(enc, wrong_key, aad=aad)


def test_multichunk_encrypted_upload_download_verify_and_recovery(tmp_path: Path):
    cfg_mgr, db, backend, engine = _make_env(tmp_path)
    engine.configure_encryption("my-strong-vault-pass", enabled=True)

    # 200 KB -> 4 chunks of 64 KB (last chunk 8 KB)
    data = os.urandom(200 * 1024)
    rec = asyncio.run(engine.upload_bytes("/Docs/report.bin", data))
    assert rec["chunk_count"] == 4
    assert rec["encrypted"] == 1
    assert rec["size"] == len(data)

    # Download & verify full SHA-256
    downloaded = asyncio.run(engine.download_file_bytes(rec))
    assert downloaded == data

    # Range read spanning chunk boundary
    async def _range_read():
        parts = []
        async for p in engine.iter_file_range(rec, start=60000, end=70000):
            parts.append(p)
        return b"".join(parts)

    assert asyncio.run(_range_read()) == data[60000:70001]

    # Verify integrity check endpoint
    ver = asyncio.run(engine.verify_file_integrity(rec["id"]))
    assert ver["ok"] is True
    assert ver["chunks_verified"] == 4

    # Locking vault blocks decryption after cache is cleared
    engine.clear_cache()
    engine.lock()
    with pytest.raises(DriveLockedError):
        asyncio.run(engine.download_file_bytes(rec))

    engine.unlock("my-strong-vault-pass")
    assert asyncio.run(engine.download_file_bytes(rec)) == data

    # Disaster recovery: verify manifest stored on Telegram is encrypted (no filename leakage!)
    found = asyncio.run(backend.find_latest_manifest_message())
    assert found is not None
    _mid, raw_manifest = found
    assert raw_manifest.startswith(b"TDV1")
    assert b"report.bin" not in raw_manifest
    assert b"Docs" not in raw_manifest

    # Wipe local DB completely, rebuild from encrypted Telegram channel manifest!
    db.close()
    cfg_mgr.db_path.unlink()
    new_db = DriveDB(cfg_mgr.db_path, backup_dir=cfg_mgr.backup_dir)
    recovered_engine = DriveEngine(cfg_mgr, new_db, backend)
    recovered_engine.unlock("my-strong-vault-pass")
    stats = asyncio.run(recovered_engine.recover_manifest_from_telegram())
    assert stats["files"] == 1
    rec2 = new_db.get_file_by_path("/Docs/report.bin")
    assert rec2 is not None
    assert asyncio.run(recovered_engine.download_file_bytes(rec2)) == data
    new_db.close()


def test_corrupt_chunk_detected(tmp_path: Path):
    _cfg_mgr, db, backend, engine = _make_env(tmp_path)
    rec = asyncio.run(engine.upload_bytes("/important.txt", b"critical data"))
    chunks = db.get_chunks(rec["id"])
    # Corrupt stored payload in mock Telegram
    backend._messages[chunks[0]["message_id"]]["data"] = b"corrupted!"
    engine.clear_cache()
    with pytest.raises(IntegrityError):
        asyncio.run(engine.download_file_bytes(rec))
    db.close()


def test_rest_api_and_webdav(tmp_path: Path):
    cfg_mgr = ConfigManager(data_dir=tmp_path / "data")
    cfg_mgr.config.chunk_size = 64 * 1024
    cfg_mgr.save()
    backend = MockTelegramBackend()
    app = create_app(config_manager=cfg_mgr, backend_override=backend)

    with TestClient(app) as client:
        # Web UI loads
        r = client.get("/")
        assert r.status_code == 200
        assert "TeleDrive" in r.text

        # Status
        st = client.get("/api/status").json()
        assert st["authorized"] is True

        # Create folder & upload via REST
        assert client.post("/api/folders", json={"path": "/Photos"}).status_code == 200
        up = client.post(
            "/api/upload",
            files={"file": ("hello.txt", b"Hello Linux Cloud!", "text/plain")},
            data={"folder": "/Photos"},
        )
        assert up.status_code == 200
        fid = up.json()["file"]["id"]

        # List files
        ls = client.get("/api/files", params={"path": "/Photos"}).json()
        assert len(ls["files"]) == 1
        assert ls["files"][0]["name"] == "hello.txt"

        # Download & Range
        dl = client.get(f"/api/download/{fid}")
        assert dl.status_code == 200
        assert dl.content == b"Hello Linux Cloud!"
        rng = client.get(f"/api/download/{fid}", headers={"Range": "bytes=0-4"})
        assert rng.status_code == 206
        assert rng.content == b"Hello"

        # WebDAV OPTIONS / PROPFIND / PUT / GET / MKCOL / MOVE / DELETE
        assert client.options("/webdav/").status_code == 200
        pf = client.request("PROPFIND", "/webdav/Photos/", headers={"Depth": "1"})
        assert pf.status_code == 207
        assert "hello.txt" in pf.text

        mk = client.request("MKCOL", "/webdav/FromDAV")
        assert mk.status_code == 201
        put = client.put("/webdav/FromDAV/note.txt", content=b"Mounted via WebDAV!")
        assert put.status_code == 201
        get_dav = client.get("/webdav/FromDAV/note.txt")
        assert get_dav.status_code == 200
        assert get_dav.content == b"Mounted via WebDAV!"

        mv = client.request(
            "MOVE",
            "/webdav/FromDAV/note.txt",
            headers={"Destination": "http://testserver/webdav/FromDAV/renamed.txt"},
        )
        assert mv.status_code == 201
        assert client.get("/webdav/FromDAV/renamed.txt").content == b"Mounted via WebDAV!"

        # Soft delete -> Trash -> Restore
        assert client.delete("/webdav/FromDAV/renamed.txt").status_code == 204
        trash = client.get("/api/trash").json()
        assert len(trash["files"]) == 1
        trashed_id = trash["files"][0]["id"]
        assert client.post(f"/api/trash/restore/file/{trashed_id}").status_code == 200
        assert client.get("/webdav/FromDAV/renamed.txt").status_code == 200

        # Permanent purge
        assert client.delete(f"/api/trash/purge/{trashed_id}").status_code == 200
        assert client.get("/webdav/FromDAV/renamed.txt").status_code == 404

        # Export manifest backup
        exp = client.get("/api/backup/export")
        assert exp.status_code == 200
        parsed = json.loads(exp.text)
        assert parsed["manifest_version"] == 1
        assert len(parsed["files"]) == 1
