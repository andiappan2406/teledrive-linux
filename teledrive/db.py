"""SQLite (WAL) metadata store with automatic backups & portable manifest export."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS folders (
    id TEXT PRIMARY KEY,
    parent_id TEXT,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    is_trashed INTEGER NOT NULL DEFAULT 0,
    trashed_at REAL,
    FOREIGN KEY (parent_id) REFERENCES folders(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    folder_id TEXT,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    sha256 TEXT NOT NULL,
    chunk_size INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    encrypted INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'UPLOADING', -- UPLOADING | COMMITTED | FAILED
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    is_trashed INTEGER NOT NULL DEFAULT 0,
    trashed_at REAL,
    FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    plain_size INTEGER NOT NULL,
    stored_size INTEGER NOT NULL,
    sha256_plain TEXT NOT NULL,
    sha256_stored TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (file_id, chunk_index),
    FOREIGN KEY (file_id) REFERENCES files(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_id, is_trashed);
CREATE INDEX IF NOT EXISTS idx_files_folder ON files(folder_id, is_trashed);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id, chunk_index);
"""


def normalize_path(path: str) -> str:
    """Normalize virtual drive paths to canonical POSIX form starting with '/'."""
    p = (path or "/").replace("\\", "/").strip()
    parts = [seg for seg in p.split("/") if seg and seg != "."]
    resolved: list[str] = []
    for seg in parts:
        if seg == "..":
            if resolved:
                resolved.pop()
        else:
            resolved.append(seg)
    return "/" + "/".join(resolved)


def split_parent_name(path: str) -> tuple[str, str]:
    norm = normalize_path(path)
    if norm == "/":
        return "/", ""
    idx = norm.rfind("/")
    parent = norm[:idx] or "/"
    name = norm[idx + 1 :]
    return parent, name


class DriveDB:
    """Thread-safe SQLite database for the virtual cloud drive index."""

    def __init__(self, db_path: Path, backup_dir: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir = Path(backup_dir) if backup_dir else self.db_path.parent / "backups"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            now = time.time()
            self._conn.execute(
                """
                INSERT OR IGNORE INTO folders (id, parent_id, name, path, created_at, updated_at)
                VALUES ('root', NULL, '', '/', ?, ?)
                """,
                (now, now),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Folders
    # ------------------------------------------------------------------

    def get_folder_by_path(self, path: str, include_trashed: bool = False) -> dict[str, Any] | None:
        norm = normalize_path(path)
        with self._lock:
            q = "SELECT * FROM folders WHERE path = ?"
            params: list[Any] = [norm]
            if not include_trashed:
                q += " AND is_trashed = 0"
            row = self._conn.execute(q, params).fetchone()
            return dict(row) if row else None

    def get_folder_by_id(self, folder_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
            return dict(row) if row else None

    def ensure_folder(self, path: str) -> dict[str, Any]:
        """Ensure folder and all parent folders exist, returning the leaf folder."""
        norm = normalize_path(path)
        if norm == "/":
            folder = self.get_folder_by_path("/", include_trashed=True)
            assert folder is not None
            return folder

        parts = [p for p in norm.split("/") if p]
        cur_path = ""
        parent_id = "root"
        last: dict[str, Any] | None = None
        now = time.time()

        with self._lock:
            for part in parts:
                cur_path += "/" + part
                row = self._conn.execute(
                    "SELECT * FROM folders WHERE path = ?", (cur_path,)
                ).fetchone()
                if row:
                    if row["is_trashed"]:
                        self._conn.execute(
                            "UPDATE folders SET is_trashed = 0, trashed_at = NULL, updated_at = ? WHERE id = ?",
                            (now, row["id"]),
                        )
                        row = self._conn.execute(
                            "SELECT * FROM folders WHERE id = ?", (row["id"],)
                        ).fetchone()
                    parent_id = row["id"]
                    last = dict(row)
                else:
                    fid = str(uuid.uuid4())
                    self._conn.execute(
                        """
                        INSERT INTO folders (id, parent_id, name, path, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (fid, parent_id, part, cur_path, now, now),
                    )
                    parent_id = fid
                    last = {
                        "id": fid,
                        "parent_id": parent_id,
                        "name": part,
                        "path": cur_path,
                        "created_at": now,
                        "updated_at": now,
                        "is_trashed": 0,
                        "trashed_at": None,
                    }
            self._conn.commit()
        assert last is not None
        return self.get_folder_by_id(last["id"]) or last

    def list_folder(self, path: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        folder = self.get_folder_by_path(path)
        if not folder:
            return [], []
        fid = folder["id"]
        with self._lock:
            subfolders = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM folders WHERE parent_id = ? AND is_trashed = 0 ORDER BY LOWER(name)",
                    (fid,),
                ).fetchall()
            ]
            files = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT * FROM files
                    WHERE folder_id = ? AND is_trashed = 0 AND status = 'COMMITTED'
                    ORDER BY LOWER(name)
                    """,
                    (fid,),
                ).fetchall()
            ]
        return subfolders, files

    def search_items(self, query: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        pattern = f"%{query.strip()}%"
        with self._lock:
            folders = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM folders WHERE path != '/' AND is_trashed = 0 AND name LIKE ? ORDER BY LOWER(path) LIMIT 100",
                    (pattern,),
                ).fetchall()
            ]
            files = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM files WHERE is_trashed = 0 AND status = 'COMMITTED' AND name LIKE ? ORDER BY LOWER(path) LIMIT 200",
                    (pattern,),
                ).fetchall()
            ]
        return folders, files

    def rename_or_move_folder(self, old_path: str, new_path: str) -> dict[str, Any]:
        old_norm = normalize_path(old_path)
        new_norm = normalize_path(new_path)
        if old_norm == "/" or new_norm == "/":
            raise ValueError("Cannot move or rename root folder.")
        if new_norm == old_norm or new_norm.startswith(old_norm + "/"):
            raise ValueError("Cannot move a folder into itself.")

        folder = self.get_folder_by_path(old_norm)
        if not folder:
            raise FileNotFoundError(f"Folder not found: {old_norm}")
        if self.get_folder_by_path(new_norm):
            raise FileExistsError(f"Destination folder already exists: {new_norm}")

        new_parent_path, new_name = split_parent_name(new_norm)
        new_parent = self.ensure_folder(new_parent_path)
        now = time.time()

        with self._lock:
            self._conn.execute(
                "UPDATE folders SET parent_id = ?, name = ?, path = ?, updated_at = ? WHERE id = ?",
                (new_parent["id"], new_name, new_norm, now, folder["id"]),
            )
            prefix = old_norm + "/"
            child_folders = self._conn.execute(
                "SELECT id, path FROM folders WHERE path LIKE ?", (prefix + "%",)
            ).fetchall()
            for cf in child_folders:
                updated_path = new_norm + cf["path"][len(old_norm) :]
                self._conn.execute(
                    "UPDATE folders SET path = ?, updated_at = ? WHERE id = ?",
                    (updated_path, now, cf["id"]),
                )
            child_files = self._conn.execute(
                "SELECT id, path FROM files WHERE path LIKE ?", (prefix + "%",)
            ).fetchall()
            for cfile in child_files:
                updated_path = new_norm + cfile["path"][len(old_norm) :]
                self._conn.execute(
                    "UPDATE files SET path = ?, updated_at = ? WHERE id = ?",
                    (updated_path, now, cfile["id"]),
                )
            self._conn.commit()

        result = self.get_folder_by_id(folder["id"])
        assert result is not None
        return result

    def trash_folder(self, path: str) -> None:
        norm = normalize_path(path)
        if norm == "/":
            raise ValueError("Cannot trash root folder.")
        folder = self.get_folder_by_path(norm)
        if not folder:
            raise FileNotFoundError(f"Folder not found: {norm}")
        now = time.time()
        prefix = norm + "/%"
        with self._lock:
            self._conn.execute(
                "UPDATE folders SET is_trashed = 1, trashed_at = ?, updated_at = ? WHERE id = ? OR path LIKE ?",
                (now, now, folder["id"], prefix),
            )
            self._conn.execute(
                "UPDATE files SET is_trashed = 1, trashed_at = ?, updated_at = ? WHERE path LIKE ?",
                (now, now, prefix),
            )
            self._conn.commit()

    def restore_folder(self, folder_id: str) -> dict[str, Any]:
        folder = self.get_folder_by_id(folder_id)
        if not folder:
            raise FileNotFoundError("Folder not found in trash.")
        now = time.time()
        prefix = folder["path"] + "/%"
        with self._lock:
            # Ensure ancestors are not trashed
            parent_path, _ = split_parent_name(folder["path"])
            if parent_path != "/":
                self.ensure_folder(parent_path)
            self._conn.execute(
                "UPDATE folders SET is_trashed = 0, trashed_at = NULL, updated_at = ? WHERE id = ? OR path LIKE ?",
                (now, folder_id, prefix),
            )
            self._conn.execute(
                "UPDATE files SET is_trashed = 0, trashed_at = NULL, updated_at = ? WHERE path LIKE ?",
                (now, prefix),
            )
            self._conn.commit()
        return self.get_folder_by_id(folder_id) or folder

    # ------------------------------------------------------------------
    # Files & Chunks
    # ------------------------------------------------------------------

    def get_file_by_path(self, path: str, include_trashed: bool = False) -> dict[str, Any] | None:
        norm = normalize_path(path)
        with self._lock:
            q = "SELECT * FROM files WHERE path = ? AND status = 'COMMITTED'"
            params: list[Any] = [norm]
            if not include_trashed:
                q += " AND is_trashed = 0"
            row = self._conn.execute(q, params).fetchone()
            return dict(row) if row else None

    def get_file_by_id(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
            return dict(row) if row else None

    def create_file_record(
        self,
        *,
        file_id: str,
        folder_id: str,
        name: str,
        path: str,
        size: int,
        mime_type: str,
        sha256: str,
        chunk_size: int,
        chunk_count: int,
        encrypted: bool,
        status: str = "UPLOADING",
    ) -> dict[str, Any]:
        norm = normalize_path(path)
        now = time.time()
        with self._lock:
            # Remove any stale incomplete upload at the exact same path
            self._conn.execute(
                "DELETE FROM files WHERE path = ? AND status != 'COMMITTED'", (norm,)
            )
            self._conn.execute(
                """
                INSERT INTO files (
                    id, folder_id, name, path, size, mime_type, sha256,
                    chunk_size, chunk_count, encrypted, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    folder_id,
                    name,
                    norm,
                    size,
                    mime_type,
                    sha256,
                    chunk_size,
                    chunk_count,
                    1 if encrypted else 0,
                    status,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        rec = self.get_file_by_id(file_id)
        assert rec is not None
        return rec

    def add_chunk(
        self,
        *,
        file_id: str,
        chunk_index: int,
        message_id: int,
        plain_size: int,
        stored_size: int,
        sha256_plain: str,
        sha256_stored: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO chunks (
                    id, file_id, chunk_index, message_id, plain_size,
                    stored_size, sha256_plain, sha256_stored, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    file_id,
                    chunk_index,
                    message_id,
                    plain_size,
                    stored_size,
                    sha256_plain,
                    sha256_stored,
                    time.time(),
                ),
            )
            self._conn.commit()

    def get_chunks(self, file_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC",
                (file_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def commit_file(self, file_id: str, sha256: str | None = None, size: int | None = None) -> None:
        now = time.time()
        with self._lock:
            if sha256 is not None and size is not None:
                self._conn.execute(
                    "UPDATE files SET status = 'COMMITTED', sha256 = ?, size = ?, updated_at = ? WHERE id = ?",
                    (sha256, size, now, file_id),
                )
            else:
                self._conn.execute(
                    "UPDATE files SET status = 'COMMITTED', updated_at = ? WHERE id = ?",
                    (now, file_id),
                )
            self._conn.commit()

    def mark_file_failed(self, file_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE files SET status = 'FAILED', updated_at = ? WHERE id = ?",
                (time.time(), file_id),
            )
            self._conn.commit()

    def rename_or_move_file(self, old_path: str, new_path: str) -> dict[str, Any]:
        old_norm = normalize_path(old_path)
        new_norm = normalize_path(new_path)
        f = self.get_file_by_path(old_norm)
        if not f:
            raise FileNotFoundError(f"File not found: {old_norm}")
        existing = self.get_file_by_path(new_norm)
        if existing and existing["id"] != f["id"]:
            raise FileExistsError(f"Destination file already exists: {new_norm}")
        new_parent_path, new_name = split_parent_name(new_norm)
        parent = self.ensure_folder(new_parent_path)
        with self._lock:
            self._conn.execute(
                "UPDATE files SET folder_id = ?, name = ?, path = ?, updated_at = ? WHERE id = ?",
                (parent["id"], new_name, new_norm, time.time(), f["id"]),
            )
            self._conn.commit()
        res = self.get_file_by_id(f["id"])
        assert res is not None
        return res

    def trash_file(self, file_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE files SET is_trashed = 1, trashed_at = ?, updated_at = ? WHERE id = ?",
                (time.time(), time.time(), file_id),
            )
            self._conn.commit()

    def restore_file(self, file_id: str) -> dict[str, Any]:
        f = self.get_file_by_id(file_id)
        if not f:
            raise FileNotFoundError("File not found.")
        parent_path, _ = split_parent_name(f["path"])
        parent = self.ensure_folder(parent_path)
        with self._lock:
            self._conn.execute(
                "UPDATE files SET folder_id = ?, is_trashed = 0, trashed_at = NULL, updated_at = ? WHERE id = ?",
                (parent["id"], time.time(), file_id),
            )
            self._conn.commit()
        return self.get_file_by_id(file_id) or f

    def delete_file_permanently(self, file_id: str) -> list[int]:
        """Delete a file record and return its Telegram message IDs for optional remote purge."""
        chunks = self.get_chunks(file_id)
        msg_ids = [c["message_id"] for c in chunks]
        with self._lock:
            self._conn.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
            self._conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
            self._conn.commit()
        return msg_ids

    def list_trash(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self._lock:
            folders = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM folders WHERE is_trashed = 1 AND path != '/' ORDER BY trashed_at DESC"
                ).fetchall()
            ]
            files = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM files WHERE is_trashed = 1 ORDER BY trashed_at DESC"
                ).fetchall()
            ]
        return folders, files

    def list_all_committed_files(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM files WHERE status = 'COMMITTED' ORDER BY path ASC"
                ).fetchall()
            ]

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            total_files = self._conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(size), 0) AS s FROM files WHERE status = 'COMMITTED' AND is_trashed = 0"
            ).fetchone()
            trashed_files = self._conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(size), 0) AS s FROM files WHERE status = 'COMMITTED' AND is_trashed = 1"
            ).fetchone()
            total_folders = self._conn.execute(
                "SELECT COUNT(*) AS c FROM folders WHERE path != '/' AND is_trashed = 0"
            ).fetchone()
            total_chunks = self._conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()
            encrypted_files = self._conn.execute(
                "SELECT COUNT(*) AS c FROM files WHERE status = 'COMMITTED' AND is_trashed = 0 AND encrypted = 1"
            ).fetchone()
        return {
            "file_count": int(total_files["c"]),
            "total_bytes": int(total_files["s"]),
            "folder_count": int(total_folders["c"]),
            "chunk_count": int(total_chunks["c"]),
            "trashed_count": int(trashed_files["c"]),
            "trashed_bytes": int(trashed_files["s"]),
            "encrypted_file_count": int(encrypted_files["c"]),
            "last_manifest_sync": self.get_meta("last_manifest_sync"),
            "manifest_message_id": self.get_meta("manifest_message_id"),
        }

    # ------------------------------------------------------------------
    # Backups & Portable Manifest (Disaster Recovery)
    # ------------------------------------------------------------------

    def backup_sqlite(self) -> Path:
        """Create a consistent SQLite snapshot using the online backup API."""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        dest = self.backup_dir / "index.latest.db"
        tmp = self.backup_dir / "index.latest.db.tmp"
        with self._lock:
            bconn = sqlite3.connect(str(tmp))
            try:
                self._conn.backup(bconn)
            finally:
                bconn.close()
        os.replace(tmp, dest)
        return dest

    def export_manifest(self) -> dict[str, Any]:
        """Export the entire drive index as a portable JSON manifest."""
        with self._lock:
            folders = [
                dict(r)
                for r in self._conn.execute("SELECT * FROM folders ORDER BY path ASC").fetchall()
            ]
            files = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM files WHERE status = 'COMMITTED' ORDER BY path ASC"
                ).fetchall()
            ]
            chunks_by_file: dict[str, list[dict[str, Any]]] = {}
            for r in self._conn.execute(
                "SELECT * FROM chunks ORDER BY file_id, chunk_index ASC"
            ).fetchall():
                d = dict(r)
                chunks_by_file.setdefault(d["file_id"], []).append(d)

        for f in files:
            f["chunks"] = chunks_by_file.get(f["id"], [])

        return {
            "manifest_version": 1,
            "exported_at": time.time(),
            "folders": folders,
            "files": files,
        }

    def import_manifest(self, manifest: dict[str, Any], merge: bool = False) -> dict[str, int]:
        """Rebuild the local SQLite index from a portable manifest JSON."""
        if manifest.get("manifest_version") != 1:
            raise ValueError("Unsupported manifest version.")

        folders = manifest.get("folders", [])
        files = manifest.get("files", [])
        imported_folders = 0
        imported_files = 0

        with self._lock:
            if not merge:
                self.backup_sqlite()
                self._conn.execute("DELETE FROM chunks")
                self._conn.execute("DELETE FROM files")
                self._conn.execute("DELETE FROM folders WHERE id != 'root'")

            # Insert folders in path-depth order so parents exist first
            for folder in sorted(folders, key=lambda x: x["path"].count("/")):
                if folder["id"] == "root" or folder["path"] == "/":
                    continue
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO folders (
                        id, parent_id, name, path, created_at, updated_at, is_trashed, trashed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        folder["id"],
                        folder.get("parent_id") or "root",
                        folder["name"],
                        normalize_path(folder["path"]),
                        folder.get("created_at", time.time()),
                        folder.get("updated_at", time.time()),
                        int(folder.get("is_trashed", 0)),
                        folder.get("trashed_at"),
                    ),
                )
                imported_folders += 1

            for f in files:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO files (
                        id, folder_id, name, path, size, mime_type, sha256,
                        chunk_size, chunk_count, encrypted, status, created_at,
                        updated_at, is_trashed, trashed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'COMMITTED', ?, ?, ?, ?)
                    """,
                    (
                        f["id"],
                        f.get("folder_id") or "root",
                        f["name"],
                        normalize_path(f["path"]),
                        int(f["size"]),
                        f.get("mime_type", "application/octet-stream"),
                        f["sha256"],
                        int(f["chunk_size"]),
                        int(f["chunk_count"]),
                        int(f.get("encrypted", 0)),
                        f.get("created_at", time.time()),
                        f.get("updated_at", time.time()),
                        int(f.get("is_trashed", 0)),
                        f.get("trashed_at"),
                    ),
                )
                for c in f.get("chunks", []):
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO chunks (
                            id, file_id, chunk_index, message_id, plain_size,
                            stored_size, sha256_plain, sha256_stored, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            c.get("id") or str(uuid.uuid4()),
                            f["id"],
                            int(c["chunk_index"]),
                            int(c["message_id"]),
                            int(c["plain_size"]),
                            int(c["stored_size"]),
                            c["sha256_plain"],
                            c["sha256_stored"],
                            c.get("created_at", time.time()),
                        ),
                    )
                imported_files += 1

            self._conn.commit()
        return {"folders": imported_folders, "files": imported_files}
