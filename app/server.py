"""HTTP front end for the read-through ZIP mount service.

Routes
------
GET  /                              HTML console
GET  /api/status                    mounts, publish numbers, byte counters
GET  /api/mounts                    light mount list (``?expand=files`` for the
                                    old full-listing payload)
POST /mnt/<name>                    upload a package; headers X-Request-Id,
                                    X-Max-Uncompressed
DELETE /mnt/<name>                  unmount
GET  /mnt/<name>/files              paginated/filterable file listing
       query: prefix, q, offset, limit, dirs
GET  /mnt/<name>/file/<p>           download (single Range -> 206, else 416)
GET  /mnt/<name>/preview/<p>        small inline preview
GET  /mnt/<name>/info               same payload as /files (page 1)
GET  /healthz                       liveness

Listings stream as JSON so a large page only costs one page's worth of
transient memory; the per-package index is shared across every mount and
never duplicated per request beyond the records actually returned.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Isolated mode (-I) drops the script directory from sys.path; the service is
# self-contained, so add only its own directory back (never the cwd).
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from store import Conflict, NotFound, Volume
from zipcheck import ZipReject

MOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REQUEST_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 64 * 1024 * 1024))
DEFAULT_LIMIT = int(os.environ.get("DEFAULT_MAX_UNCOMPRESSED", 512 * 1024 * 1024))
PREVIEW_BYTES = 256 * 1024
UPLOAD_CHUNK = 256 * 1024
RESERVE_BYTES = 1 * 1024 * 1024
DEFAULT_PAGE = 500
MAX_PAGE = 10000

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class BadRequest(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    server_version = "MountVol/2.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- utilities
    @property
    def volume(self) -> Volume:
        return self.server.volume  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # keep stdout clean, one line per request
        sys.stdout.write("%s - %s\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()

    def _json(self, status: int, payload, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str, message: str, **extra) -> None:
        payload = {"ok": False, "error": {"code": code, "message": message}}
        payload["error"].update(extra)
        self._json(status, payload)

    # --------------------------------------------------------------- routing
    def do_GET(self):  # noqa: N802
        try:
            self._route("GET")
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_HEAD(self):  # noqa: N802
        try:
            self._route("GET")
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self):  # noqa: N802
        try:
            self._route("POST")
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_DELETE(self):  # noqa: N802
        try:
            self._route("DELETE")
        except (BrokenPipeError, ConnectionResetError):
            return

    def _route(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        try:
            if path in ("/", "/index.html") and method == "GET":
                return self._static("index.html", "text/html; charset=utf-8")
            if path == "/healthz" and method == "GET":
                return self._json(200, {"ok": True})
            if path == "/api/status" and method == "GET":
                return self._json(200, {"ok": True, "data": self.volume.status()})
            if path == "/api/mounts" and method == "GET":
                expand = _first(query, "expand") in ("files", "1", "true")
                return self._json(
                    200, {"ok": True, "data": self.volume.list_mounts(expand)}
                )

            parts = [p for p in path.split("/") if p]
            if len(parts) >= 2 and parts[0] == "mnt":
                name = parts[1]
                if not MOUNT_RE.match(name):
                    return self._error(400, "bad_mount_name", "invalid mount name")
                rest = parts[2:]
                if not rest and method == "POST":
                    return self._upload(name)
                if not rest and method == "DELETE":
                    return self._unmount(name)
                if rest == ["files"] and method == "GET":
                    return self._files(name, query)
                if len(rest) >= 2 and rest[0] in ("file", "preview") and method == "GET":
                    rel_path = "/".join(rest[1:])
                    return self._download(name, rel_path, preview=rest[0] == "preview")
                if rest == ["info"] and method == "GET":
                    return self._files(name, query)
            return self._error(404, "not_found", "no such route")
        except BadRequest as exc:
            return self._error(400, "bad_request", str(exc))
        except NotFound as exc:
            return self._error(404, "not_found", str(exc))
        except Conflict as exc:
            return self._error(409, "request_conflict", str(exc))
        except ZipReject as exc:
            return self._reject(exc)
        except Exception as exc:  # pragma: no cover - last-resort containment
            sys.stderr.write("internal error: %r\n" % (exc,))
            return self._error(500, "internal", "internal server error")

    # --------------------------------------------------------------- handlers
    def _reject(self, exc: ZipReject) -> None:
        self._error(
            422, exc.code, exc.message, offset=exc.offset,
            reason="package rejected; no publish number was consumed",
        )

    def _static(self, name: str, ctype: str) -> None:
        try:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                body = f.read()
        except OSError:
            return self._error(404, "not_found", "asset missing")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _unmount(self, name: str) -> None:
        self.volume.unmount(name)
        self._json(200, {"ok": True, "data": {"name": name, "unmounted": True},
                         "status": self.volume.status()})

    # -------------------------------------------------------------- listings
    @staticmethod
    def _page_params(query: dict) -> tuple[bytes, bytes, int, int | None, bool]:
        prefix = _first(query, "prefix", "").encode("utf-8")
        needle = _first(query, "q", "").encode("utf-8")
        try:
            offset = max(0, int(_first(query, "offset", "0")))
            limit_raw = _first(query, "limit")
            if limit_raw is None or limit_raw == "":
                # No explicit limit: return everything (legacy callers), but
                # still streamed so the process never holds the whole JSON.
                limit: int | None = None
            else:
                limit = int(limit_raw)
                if limit < 0:
                    raise ValueError
                limit = min(limit, MAX_PAGE)
        except ValueError:
            raise BadRequest("offset/limit must be non-negative integers") from None
        include_dirs = _first(query, "dirs") in ("1", "true", "yes")
        return prefix, needle, offset, limit, include_dirs

    def _files(self, name: str, query: dict) -> None:
        prefix, needle, offset, limit, include_dirs = self._page_params(query)
        mount, index, matched, page = self.volume.query_files(
            name, prefix, needle, offset, limit, include_dirs
        )
        payload_meta = {
            "name": mount.name,
            "version": mount.version,
            "package_id": mount.package_id,
            "package_size": mount.package_size,
            "created": mount.created,
            "request_id": mount.request_id,
            "file_count": index.file_count(),
            "entry_count": index.count,
            "total_uncompressed": index.total_uncompressed,
            "active_bytes": self.volume.active_bytes(),
            "unique_bytes": self.volume.unique_bytes(),
            "volume_bytes": self.volume.volume_bytes(),
        }
        pagination = {
            "offset": offset,
            "limit": limit,
            "matched": matched,
            "returned": len(page),
            "has_more": limit is not None and offset + len(page) < matched,
            "prefix": prefix.decode("utf-8", "replace"),
            "q": needle.decode("utf-8", "replace"),
        }
        if self.command == "HEAD":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self._stream_files(payload_meta, pagination, index, page)

    def _stream_files(self, meta: dict, pagination: dict,
                      index, page: list[int]) -> None:
        """Chunked JSON listing; only one page of records is materialized.

        The legacy shape ``data.files`` is preserved (one page at a time);
        ``pagination`` sits beside ``data`` for the paged console.
        """
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        w = self.wfile

        def write_raw(text: str) -> None:
            data = text.encode("utf-8")
            w.write(("%x\r\n" % len(data)).encode("ascii") + data + b"\r\n")

        # {"ok":true,"data":{...meta...,"files":[ ... ]},"pagination":{...}}
        meta_json = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        # meta_json is an object; replace its closing brace with the files key.
        write_raw('{"ok":true,"data":' + meta_json[:-1] + ',"files":[')
        # Bulk column-to-JSON encoding keeps full listings cheap; emit in
        # bounded chunks so a page never materializes the whole response twice.
        CHUNK_RECORDS = 2048
        emitted = 0
        total = len(page)
        while emitted < total:
            window = page[emitted:emitted + CHUNK_RECORDS]
            piece = index.records_json(window, skip_dirs=False)
            if emitted and piece:
                piece = "," + piece
            write_raw(piece)
            emitted += len(window)
        page_json = json.dumps(pagination, ensure_ascii=False,
                               separators=(",", ":"))
        write_raw(']},"pagination":' + page_json + "}")
        w.write(b"0\r\n\r\n")

    # ---------------------------------------------------------------- upload
    def _upload(self, name: str) -> None:
        request_id = (self.headers.get("X-Request-Id") or "").strip()
        if not request_id or not REQUEST_RE.match(request_id):
            raise BadRequest("X-Request-Id header is required and must be 1-128 safe characters")
        limit_raw = self.headers.get("X-Max-Uncompressed")
        if limit_raw is None:
            limit = DEFAULT_LIMIT
        else:
            try:
                limit = int(limit_raw)
            except ValueError:
                raise BadRequest("X-Max-Uncompressed must be an integer") from None
            if limit < 0:
                raise BadRequest("X-Max-Uncompressed must not be negative")
        expected = self.headers.get("Content-Length")
        if expected is None:
            raise BadRequest("Content-Length is required")
        try:
            expected_size = int(expected)
        except ValueError:
            raise BadRequest("Content-Length is invalid") from None
        if expected_size <= 0 or expected_size > MAX_UPLOAD_BYTES:
            raise BadRequest("upload body must be between 1 and %d bytes" % MAX_UPLOAD_BYTES)
        if expected_size > self.server.max_body:  # type: ignore[attr-defined]
            return self._error(413, "too_large", "upload body exceeds the configured limit")
        try:
            free = shutil.disk_usage(self.volume.root).free
        except OSError:
            free = expected_size
        if expected_size + RESERVE_BYTES > free:
            self._error(507, "insufficient_storage",
                        "not enough volume space for this upload")
            return

        temp_path, hasher = self.volume.create_temp()
        try:
            with open(temp_path, "wb") as out:
                remaining = expected_size
                while remaining:
                    chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                    if not chunk:
                        raise BadRequest("body is truncated")
                    out.write(chunk)
                    hasher.update(chunk)
                    remaining -= len(chunk)
                out.flush()
                os.fsync(out.fileno())
            snap, replayed, created = self.volume.commit(
                name, request_id, temp_path, hasher.hexdigest(), limit, expected_size
            )
        finally:
            if os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

        status = 200 if replayed else (201 if created else 200)
        self._json(
            status,
            {
                "ok": True,
                "data": {
                    "name": snap.name,
                    "version": snap.version,
                    "package_id": snap.package_id,
                    "package_size": snap.package_size,
                    "request_id": snap.request_id,
                    "created": snap.created,
                    "replayed": replayed,
                    "created_mount": created,
                    "files": snap.files(),
                },
                "status": self.volume.status(),
            },
            headers={"X-Publish-Version": str(snap.version)},
        )

    # ---------------------------------------------------------------- reading
    def _download(self, name: str, rel_path: str, preview: bool) -> None:
        try:
            snap, fileobj, record = self.volume.acquire(name, rel_path)
        except NotFound:
            self._error(404, "not_found", "file or mount does not exist")
            return
        try:
            size = record["size"]
            method = record["method"]
            csize = record["compressed_size"]
            data_offset = record["offset"]
            start, end = 0, size - 1
            status = 200
            rng = self.headers.get("Range")
            addressable = min(size, PREVIEW_BYTES) if preview else size
            if not preview and rng:
                parsed = self._parse_range(rng, size)
                if parsed is None:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    return
                start, end = parsed
                status = 206
            elif rng and preview:
                parsed = self._parse_range(rng, size, cap=addressable)
                if parsed is None:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % addressable)
                    self.send_header("Content-Length", "0")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    return
                start, end = parsed
                status = 206
            if preview:
                end = min(end, addressable - 1)
            length = end - start + 1

            content_type = _guess_type(record["name"])
            if preview and content_type.startswith("text/"):
                content_type = "text/plain; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            filename = record["name"].rsplit("/", 1)[-1]
            self.send_header(
                "Content-Disposition",
                'inline' if preview else _disposition(filename),
            )
            self.send_header("X-Package-Version", str(snap.version))
            self.send_header("X-Package-Id", snap.package_id)
            self.send_header("Cache-Control", "no-store")
            if status == 206:
                self.send_header("Content-Range",
                                 "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            if self.command == "HEAD":
                return
            self._stream(fileobj, record, start, length, csize, method, data_offset)
        finally:
            try:
                fileobj.close()
            finally:
                self.volume.release(snap.package_id)

    @staticmethod
    def _parse_range(header: str, size: int, cap: int | None = None) -> tuple[int, int] | None:
        """Parse one ``bytes=`` range.  ``cap`` limits the addressable length."""
        limit = size if cap is None else max(0, min(size, cap))
        if limit == 0:
            return None
        if not header.startswith("bytes="):
            return None
        spec = header[len("bytes="):].strip()
        if "," in spec:
            return None  # only a single range is supported
        if "-" not in spec:
            return None
        first, last = spec.split("-", 1)
        try:
            if first == "":
                if last == "":
                    return None
                suffix = int(last)
                if suffix <= 0:
                    return None
                if suffix >= limit:
                    return 0, limit - 1
                return limit - suffix, limit - 1
            start = int(first)
            if start < 0 or start >= limit:
                return None
            if last == "":
                return start, limit - 1
            end = int(last)
            if end < start:
                return None
            return start, min(end, limit - 1)
        except ValueError:
            return None

    def _stream(self, f, record, start: int, length: int, csize: int,
                method: int, data_offset: int) -> None:
        if method == 0:
            if csize != record["size"]:
                raise NotFound("stored entry has inconsistent sizes")
            f.seek(data_offset + start)
            remaining = length
            while remaining:
                chunk = f.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise NotFound("package data is truncated")
                self.wfile.write(chunk)
                remaining -= len(chunk)
            return

        import zlib

        dec = zlib.decompressobj(-15)
        f.seek(data_offset)
        remaining_in = csize
        skip = start
        sent = 0
        while sent < length:
            if dec.unconsumed_tail:
                data = dec.unconsumed_tail
            elif remaining_in:
                data = f.read(min(UPLOAD_CHUNK, remaining_in))
                if not data:
                    raise NotFound("package data is truncated")
                remaining_in -= len(data)
            else:
                data = b""
            try:
                out = dec.decompress(data, min(UPLOAD_CHUNK, length - sent + skip))
            except zlib.error as exc:
                raise NotFound("package data is corrupt: %s" % exc) from None
            if skip:
                if len(out) <= skip:
                    skip -= len(out)
                    out = b""
                else:
                    out = out[skip:]
                    skip = 0
            if out:
                self.wfile.write(out)
                sent += len(out)
            if dec.eof:
                break
            if not data and not out:
                raise NotFound("package data ended early")


def _first(query: dict, key: str, default: str | None = None) -> str | None:
    values = query.get(key)
    if not values:
        return default
    return values[0]


def _disposition(filename: str) -> str:
    from urllib.parse import quote

    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_"
                         for c in filename)
    return 'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (
        ascii_name or "download", quote(filename, safe=""))


def _guess_type(path: str) -> str:
    import mimetypes

    ctype, encoding = mimetypes.guess_type(path)
    if ctype is None:
        return "application/octet-stream"
    if encoding:
        return "application/octet-stream"
    return ctype


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, volume: Volume, max_body: int = MAX_UPLOAD_BYTES):
        super().__init__(addr, Handler)
        self.volume = volume
        self.max_body = max_body


def main() -> int:
    root = os.environ.get("VOLUME_ROOT", os.path.join(os.getcwd(), "volume"))
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    volume = Volume(root)
    server = Server((host, port), volume)
    sys.stdout.write(
        "mount service listening on %s:%d (volume %s)\n" % (host, port, volume.root)
    )
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
