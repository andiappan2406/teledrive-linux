"""Lightweight async WebDAV server (Class 1) for native Linux file manager mounting.

Works directly with GNOME Files / Nautilus (dav://127.0.0.1:8765/webdav/),
KDE Dolphin (webdav://), Thunar, gio mount, and rclone.
"""

from __future__ import annotations

import email.utils
import io
import mimetypes
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from .db import normalize_path, split_parent_name
from .engine import DriveEngine, DriveLockedError

DAV_NS = "DAV:"
ET.register_namespace("D", DAV_NS)


def _detect_mime(path: str, stored_mime: str | None) -> str:
    low = (path or "").lower()
    if low.endswith((".tar.gz", ".tgz")):
        return "application/x-compressed-tar"
    if low.endswith(".tar.xz"):
        return "application/x-xz-compressed-tar"
    if low.endswith(".tar.bz2"):
        return "application/x-bzip-compressed-tar"
    if stored_mime and stored_mime != "application/octet-stream":
        return stored_mime
    guessed, _ = mimetypes.guess_type(path)
    return guessed or stored_mime or "application/octet-stream"


def _http_date(ts: float | None) -> str:
    return email.utils.formatdate(ts or 0, usegmt=True)


def _href(prefix: str, virtual_path: str, is_dir: bool) -> str:
    norm = normalize_path(virtual_path)
    quoted = urllib.parse.quote(norm, safe="/")
    if is_dir and not quoted.endswith("/"):
        quoted += "/"
    return f"{prefix}{quoted}"


def _build_prop_response(
    prefix: str,
    virtual_path: str,
    *,
    is_dir: bool,
    size: int = 0,
    mime_type: str = "httpd/unix-directory",
    created_at: float = 0,
    updated_at: float = 0,
) -> ET.Element:
    resp = ET.Element(f"{{{DAV_NS}}}response")
    href = ET.SubElement(resp, f"{{{DAV_NS}}}href")
    href.text = _href(prefix, virtual_path, is_dir)

    propstat = ET.SubElement(resp, f"{{{DAV_NS}}}propstat")
    prop = ET.SubElement(propstat, f"{{{DAV_NS}}}prop")

    _, name = split_parent_name(virtual_path)
    disp = ET.SubElement(prop, f"{{{DAV_NS}}}displayname")
    disp.text = name or "TeleDrive"

    res_type = ET.SubElement(prop, f"{{{DAV_NS}}}resourcetype")
    if is_dir:
        ET.SubElement(res_type, f"{{{DAV_NS}}}collection")
        # RFC 4331 quota so file managers (GNOME Files / Dolphin) don't report 0 B free
        q_avail = ET.SubElement(prop, f"{{{DAV_NS}}}quota-available-bytes")
        q_avail.text = str(1024**5)  # 1 PB virtual quota
        q_used = ET.SubElement(prop, f"{{{DAV_NS}}}quota-used-bytes")
        q_used.text = "0"

    if not is_dir:
        clen = ET.SubElement(prop, f"{{{DAV_NS}}}getcontentlength")
        clen.text = str(int(size))
        ctype = ET.SubElement(prop, f"{{{DAV_NS}}}getcontenttype")
        ctype.text = mime_type

    lastmod = ET.SubElement(prop, f"{{{DAV_NS}}}getlastmodified")
    lastmod.text = _http_date(updated_at)

    cdate = ET.SubElement(prop, f"{{{DAV_NS}}}creationdate")
    cdate.text = _http_date(created_at)

    status = ET.SubElement(propstat, f"{{{DAV_NS}}}status")
    status.text = "HTTP/1.1 200 OK"
    return resp


def create_webdav_router(get_engine) -> APIRouter:
    """Create a FastAPI APIRouter implementing WebDAV under /webdav."""
    router = APIRouter()
    prefix = "/webdav"
    allow_methods = "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY, PROPFIND"

    def _dav_headers() -> dict[str, str]:
        return {
            "DAV": "1",
            "Allow": allow_methods,
            "MS-Author-Via": "DAV",
        }

    def _resolve_dav_path(raw_path: str) -> str:
        decoded = urllib.parse.unquote(raw_path or "")
        return normalize_path("/" + decoded)

    @router.api_route(
        "/webdav",
        methods=["OPTIONS", "PROPFIND", "GET", "HEAD", "MKCOL", "PUT", "DELETE", "MOVE", "COPY"],
    )
    @router.api_route(
        "/webdav/{subpath:path}",
        methods=["OPTIONS", "PROPFIND", "GET", "HEAD", "MKCOL", "PUT", "DELETE", "MOVE", "COPY"],
    )
    async def webdav_handler(request: Request, subpath: str = "") -> Response:
        engine: DriveEngine = get_engine()
        method = request.method.upper()
        vpath = _resolve_dav_path(subpath)

        if method == "OPTIONS":
            return Response(status_code=200, headers=_dav_headers())

        if method == "PROPFIND":
            depth = request.headers.get("Depth", "1").lower()
            folder = engine.db.get_folder_by_path(vpath)
            file_rec = None if folder else engine.db.get_file_by_path(vpath)
            if not folder and not file_rec:
                return Response(status_code=404, headers=_dav_headers())

            multistatus = ET.Element(f"{{{DAV_NS}}}multistatus")
            if folder:
                multistatus.append(
                    _build_prop_response(
                        prefix,
                        folder["path"],
                        is_dir=True,
                        created_at=folder["created_at"],
                        updated_at=folder["updated_at"],
                    )
                )
                if depth != "0":
                    subfolders, files = engine.db.list_folder(folder["path"])
                    for sf in subfolders:
                        multistatus.append(
                            _build_prop_response(
                                prefix,
                                sf["path"],
                                is_dir=True,
                                created_at=sf["created_at"],
                                updated_at=sf["updated_at"],
                            )
                        )
                    for f in files:
                        multistatus.append(
                            _build_prop_response(
                                prefix,
                                f["path"],
                                is_dir=False,
                                size=f["size"],
                                mime_type=_detect_mime(f["path"], f["mime_type"]),
                                created_at=f["created_at"],
                                updated_at=f["updated_at"],
                            )
                        )
            elif file_rec:
                multistatus.append(
                    _build_prop_response(
                        prefix,
                        file_rec["path"],
                        is_dir=False,
                        size=file_rec["size"],
                        mime_type=_detect_mime(file_rec["path"], file_rec["mime_type"]),
                        created_at=file_rec["created_at"],
                        updated_at=file_rec["updated_at"],
                    )
                )

            xml_bytes = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(
                multistatus, encoding="utf-8"
            )
            return Response(
                content=xml_bytes,
                status_code=207,
                media_type="application/xml; charset=utf-8",
                headers=_dav_headers(),
            )

        if method == "MKCOL":
            if engine.db.get_folder_by_path(vpath) or engine.db.get_file_by_path(vpath):
                return Response(status_code=405, headers=_dav_headers())
            engine.db.ensure_folder(vpath)
            return Response(status_code=201, headers=_dav_headers())

        if method in ("GET", "HEAD"):
            file_rec = engine.db.get_file_by_path(vpath)
            if not file_rec:
                if engine.db.get_folder_by_path(vpath):
                    return Response(status_code=200, content=b"", headers=_dav_headers())
                return Response(status_code=404, headers=_dav_headers())

            total = int(file_rec["size"])
            base_headers: dict[str, Any] = {
                **_dav_headers(),
                "Accept-Ranges": "bytes",
                "Last-Modified": _http_date(file_rec["updated_at"]),
                "ETag": f'"{file_rec["sha256"][:32]}"',
            }
            detected_mime = _detect_mime(file_rec["path"], file_rec["mime_type"])
            if method == "HEAD":
                base_headers["Content-Length"] = str(total)
                return Response(
                    status_code=200,
                    media_type=detected_mime,
                    headers=base_headers,
                )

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
                    return Response(
                        status_code=416,
                        headers={"Content-Range": f"bytes */{total}", **_dav_headers()},
                    )
                status_code = 206
                base_headers["Content-Range"] = f"bytes {start}-{end}/{total}"

            base_headers["Content-Length"] = str((end - start + 1) if total > 0 else 0)
            try:
                if not engine.is_unlocked and file_rec.get("encrypted"):
                    raise DriveLockedError("Vault is locked.")
                gen = engine.iter_file_range(file_rec, start=start, end=end)
                return StreamingResponse(
                    gen,
                    status_code=status_code,
                    media_type=detected_mime,
                    headers=base_headers,
                )
            except DriveLockedError as exc:
                return Response(status_code=423, content=str(exc), headers=_dav_headers())

        if method == "PUT":
            body = await request.body()
            try:
                await engine.upload_stream(vpath, io.BytesIO(body))
            except DriveLockedError as exc:
                return Response(status_code=423, content=str(exc), headers=_dav_headers())
            except Exception as exc:
                return Response(status_code=500, content=str(exc), headers=_dav_headers())
            return Response(status_code=201, headers=_dav_headers())

        if method == "DELETE":
            file_rec = engine.db.get_file_by_path(vpath)
            if file_rec:
                engine.db.trash_file(file_rec["id"])
                return Response(status_code=204, headers=_dav_headers())
            folder = engine.db.get_folder_by_path(vpath)
            if folder and folder["path"] != "/":
                engine.db.trash_folder(folder["path"])
                return Response(status_code=204, headers=_dav_headers())
            return Response(status_code=404, headers=_dav_headers())

        if method == "MOVE":
            dest_hdr = request.headers.get("Destination", "")
            if not dest_hdr:
                return Response(status_code=400, headers=_dav_headers())
            parsed = urllib.parse.urlparse(dest_hdr)
            dest_path = urllib.parse.unquote(parsed.path)
            if dest_path.startswith(prefix):
                dest_path = dest_path[len(prefix) :]
            new_vpath = normalize_path(dest_path)
            try:
                if engine.db.get_file_by_path(vpath):
                    engine.db.rename_or_move_file(vpath, new_vpath)
                    return Response(status_code=201, headers=_dav_headers())
                if engine.db.get_folder_by_path(vpath):
                    engine.db.rename_or_move_folder(vpath, new_vpath)
                    return Response(status_code=201, headers=_dav_headers())
                return Response(status_code=404, headers=_dav_headers())
            except FileExistsError:
                return Response(status_code=412, headers=_dav_headers())
            except ValueError as exc:
                return Response(status_code=400, content=str(exc), headers=_dav_headers())

        if method == "COPY":
            dest_hdr = request.headers.get("Destination", "")
            if not dest_hdr:
                return Response(status_code=400, headers=_dav_headers())
            parsed = urllib.parse.urlparse(dest_hdr)
            dest_path = urllib.parse.unquote(parsed.path)
            if dest_path.startswith(prefix):
                dest_path = dest_path[len(prefix) :]
            new_vpath = normalize_path(dest_path)
            file_rec = engine.db.get_file_by_path(vpath)
            if not file_rec:
                return Response(status_code=404, headers=_dav_headers())
            data = await engine.download_file_bytes(file_rec)
            await engine.upload_bytes(new_vpath, data, mime_type=file_rec["mime_type"])
            return Response(status_code=201, headers=_dav_headers())

        return Response(status_code=405, headers=_dav_headers())

    return router
