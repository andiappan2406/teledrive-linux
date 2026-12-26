#!/usr/bin/env python3
"""TeleDrive Linux CLI entry point."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import webbrowser

import uvicorn

from teledrive.config import ConfigManager
from teledrive.db import DriveDB
from teledrive.server import create_app


def cmd_serve(args: argparse.Namespace) -> None:
    cfg_mgr = ConfigManager()
    host = args.host or cfg_mgr.config.host
    port = args.port or cfg_mgr.config.port
    cfg_mgr.config.host = host
    cfg_mgr.config.port = port
    cfg_mgr.save()

    app = create_app(config_manager=cfg_mgr)
    url = f"http://{host}:{port}/"
    print(f"TeleDrive Linux running at {url}")
    print(f"WebDAV mount URL:          dav://{host}:{port}/webdav/")
    print(f"Data directory:            {cfg_mgr.data_dir}")

    if not args.no_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="info")


def cmd_status(_args: argparse.Namespace) -> None:
    cfg_mgr = ConfigManager()
    db = DriveDB(cfg_mgr.db_path, backup_dir=cfg_mgr.backup_dir)
    info = {
        "data_dir": str(cfg_mgr.data_dir),
        "config": cfg_mgr.config.to_public_dict(),
        "stats": db.get_stats(),
    }
    print(json.dumps(info, indent=2))


def cmd_export_manifest(args: argparse.Namespace) -> None:
    cfg_mgr = ConfigManager()
    db = DriveDB(cfg_mgr.db_path, backup_dir=cfg_mgr.backup_dir)
    manifest = db.export_manifest()
    out = args.output
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    print(f"Exported manifest ({len(manifest['files'])} files, {len(manifest['folders'])} folders) to {out}")


def cmd_import_manifest(args: argparse.Namespace) -> None:
    cfg_mgr = ConfigManager()
    db = DriveDB(cfg_mgr.db_path, backup_dir=cfg_mgr.backup_dir)
    with open(args.input, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    stats = db.import_manifest(manifest, merge=args.merge)
    print(f"Imported {stats['files']} files and {stats['folders']} folders into {cfg_mgr.db_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TeleDrive Linux - Telegram Cloud Drive")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Start the TeleDrive Web UI + WebDAV server")
    p_serve.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=None, help="Bind port (default 8765)")
    p_serve.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    p_serve.set_defaults(func=cmd_serve)

    p_status = sub.add_parser("status", help="Show local config and drive statistics")
    p_status.set_defaults(func=cmd_status)

    p_exp = sub.add_parser("export-manifest", help="Export drive index to a JSON backup file")
    p_exp.add_argument("output", help="Output JSON path")
    p_exp.set_defaults(func=cmd_export_manifest)

    p_imp = sub.add_parser("import-manifest", help="Rebuild drive index from a JSON backup file")
    p_imp.add_argument("input", help="Input JSON path")
    p_imp.add_argument("--merge", action="store_true", help="Merge instead of replacing local index")
    p_imp.set_defaults(func=cmd_import_manifest)

    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        args = parser.parse_args(["serve"] + (argv or []))
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
