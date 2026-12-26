"""Configuration and persistent path management for TeleDrive Linux."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = Path(
    os.environ.get("TELEDRIVE_DATA_DIR", str(Path.home() / ".local" / "share" / "teledrive"))
)


@dataclass
class AppConfig:
    api_id: int | None = None
    api_hash: str = ""
    phone: str = ""
    channel_id: int | None = None
    channel_title: str = ""
    # Chunk size in bytes: 20 MB default for fast streaming, reliable resume & low RAM
    chunk_size: int = 20 * 1024 * 1024
    # Encryption settings (AES-256-GCM per chunk)
    encryption_enabled: bool = False
    encryption_salt_b64: str = ""
    # Server settings
    host: str = "127.0.0.1"
    port: int = 8765
    # Safety & retention
    auto_sync_manifest: bool = True
    max_cache_mb: int = 2048
    trash_retention_days: int = 30
    # Internal metadata
    extra: dict = field(default_factory=dict)

    def to_public_dict(self) -> dict:
        return {
            "configured": bool(self.api_id and self.api_hash),
            "channel_selected": self.channel_id is not None,
            "channel_id": self.channel_id,
            "channel_title": self.channel_title,
            "phone": self.phone,
            "chunk_size": self.chunk_size,
            "chunk_size_mb": round(self.chunk_size / (1024 * 1024), 1),
            "encryption_enabled": self.encryption_enabled,
            "host": self.host,
            "port": self.port,
            "auto_sync_manifest": self.auto_sync_manifest,
            "max_cache_mb": self.max_cache_mb,
            "trash_retention_days": self.trash_retention_days,
            "webdav_url": f"http://{self.host}:{self.port}/webdav/",
            "dav_url": f"dav://{self.host}:{self.port}/webdav/",
        }


class ConfigManager:
    """Manages loading and saving config atomically on disk."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.db_path = self.data_dir / "index.db"
        self.session_path = self.data_dir / "telegram"
        self.cache_dir = self.data_dir / "cache"
        self.backup_dir = self.data_dir / "backups"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.config = self._load()

    def _load(self) -> AppConfig:
        if not self.config_path.exists():
            return AppConfig()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            known = {f for f in AppConfig.__dataclass_fields__}
            filtered = {k: v for k, v in raw.items() if k in known}
            return AppConfig(**filtered)
        except Exception:
            # Keep corrupt config aside rather than silently overwriting user data
            backup = self.backup_dir / "config.corrupt.json"
            try:
                backup.write_bytes(self.config_path.read_bytes())
            except OSError:
                pass
            return AppConfig()

    def save(self, config: AppConfig | None = None) -> AppConfig:
        if config is not None:
            self.config = config
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.config), indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.config_path)
        return self.config
