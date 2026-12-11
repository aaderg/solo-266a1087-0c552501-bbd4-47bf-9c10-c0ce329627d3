"""Crash-safe volume storage and publish numbering.

Layout under ``VOLUME_ROOT``::

    state.json            committed mount table and publish counter
    packages/<sha>.zip    immutable, content-addressed validated packages
    tmp/                  in-progress uploads (removed at startup)

A package is written and fsynced before the state that references it is
atomically replaced.  A crash therefore leaves either the previous state or
the new one, never a mount pointing at a partial file; orphan blobs and
temporary uploads are swept at startup.

Readers pin the package they stream from, so a hot swap or unmount unlinks
the old blob only after every in-flight download has drained.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass

from zipcheck import Archive, ZipReject, parse, validate

STATE_VERSION = 1
TMP_PREFIX = "upload-"


@dataclass(frozen=True)
class Snapshot:
    name: str
    version: int
    package_id: str
    package_size: int
    created: str
    request_id: str
    entries: tuple[dict, ...]

    def files(self) -> list[dict]:
        return [dict(e) for e in self.entries if not e["dir"]]

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "package_id": self.package_id,
            "package_size": self.package_size,
            "created": self.created,
            "request_id": self.request_id,
            "files": self.files(),
        }


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Volume:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.state_path = os.path.join(self.root, "state.json")
        self.packages_dir = os.path.join(self.root, "packages")
        self.tmp_dir = os.path.join(self.root, "tmp")
        os.makedirs(self.packages_dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.generation = 0
        self.mounts: dict[str, Snapshot] = {}
        self.requests: dict[str, dict] = {}
        self._pins: dict[str, int] = {}
        self._load()
        self._sweep_startup()

    # ------------------------------------------------------------------ state
    def _load(self) -> None:
        try:
            with open(self.state_path, "rb") as f:
                raw = f.read(64 * 1024 * 1024)
        except FileNotFoundError:
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            # Never trust a half-written state file; atomic replace makes this
            # nearly impossible, but a corrupt state must not take the service
            # down.  Confirmed mounts are simply lost, packages get swept.
            return
        self.generation = int(data.get("generation", 0))
        self.requests = {str(k): dict(v) for k, v in data.get("requests", {}).items()}
        for name, rec in data.get("mounts", {}).items():
            pid = rec.get("package_id", "")
            path = self.package_path(pid)
            if not pid or not os.path.isfile(path):
                continue
            try:
                archive = parse(path)
            except ZipReject:
                continue
            snap = Snapshot(
                name=name,
                version=int(rec["version"]),
                package_id=pid,
                package_size=int(rec.get("package_size", os.path.getsize(path))),
                created=str(rec.get("created", "")),
                request_id=str(rec.get("request_id", "")),
                entries=tuple(e.record for e in archive.entries),
            )
            self.mounts[name] = snap
            self.generation = max(self.generation, snap.version)

    def _write_state(self) -> None:
        data = {
            "format": STATE_VERSION,
            "generation": self.generation,
            "mounts": {
                name: {
                    "version": s.version,
                    "package_id": s.package_id,
                    "package_size": s.package_size,
                    "created": s.created,
                    "request_id": s.request_id,
                }
                for name, s in self.mounts.items()
            },
            "requests": self.requests,
        }
        blob = json.dumps(data, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
        tmp = self.state_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            view = memoryview(blob)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.state_path)
        self._fsync_dir(self.root)

    @staticmethod
    def _fsync_dir(path: str) -> None:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _sweep_startup(self) -> None:
        with self.lock:
            for name in os.listdir(self.tmp_dir):
                try:
                    os.unlink(os.path.join(self.tmp_dir, name))
                except OSError:
                    pass
            self._gc_locked()

    # --------------------------------------------------------------- helpers
    def package_path(self, package_id: str) -> str:
        return os.path.join(self.packages_dir, package_id + ".zip")

    def _gc_locked(self) -> None:
        live = {s.package_id for s in self.mounts.values()}
        if not os.path.isdir(self.packages_dir):
            return
        for fname in os.listdir(self.packages_dir):
            if not fname.endswith(".zip"):
                continue
            pid = fname[:-4]
            if pid in live or self._pins.get(pid, 0) > 0:
                continue
            try:
                os.unlink(os.path.join(self.packages_dir, fname))
            except OSError:
                pass

    def volume_bytes(self) -> int:
        total = 0
        for base, _dirs, files in os.walk(self.root):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(base, fname))
                except OSError:
                    pass
        return total

    def active_bytes(self) -> int:
        with self.lock:
            return sum(s.package_size for s in self.mounts.values())

    def list_mounts(self) -> list[dict]:
        with self.lock:
            out = []
            for name in sorted(self.mounts):
                snap = self.mounts[name]
                out.append({
                    "name": snap.name,
                    "version": snap.version,
                    "package_id": snap.package_id,
                    "package_size": snap.package_size,
                    "created": snap.created,
                    "request_id": snap.request_id,
                    "files": [dict(e) for e in snap.entries],
                    "active_bytes": self.active_bytes(),
                    "volume_bytes": self.volume_bytes(),
                })
            return out

    def status(self) -> dict:
        with self.lock:
            return {
                "generation": self.generation,
                "mounts": [self._mount_summary(s) for _, s in sorted(self.mounts.items())],
                "active_bytes": self.active_bytes(),
                "volume_bytes": self.volume_bytes(),
            }

    @staticmethod
    def _mount_summary(snap: Snapshot) -> dict:
        return {
            "name": snap.name,
            "version": snap.version,
            "package_id": snap.package_id,
            "package_size": snap.package_size,
            "created": snap.created,
            "file_count": sum(1 for e in snap.entries if not e["dir"]),
            "total_uncompressed": sum(e["size"] for e in snap.entries),
        }

    # -------------------------------------------------------------- mutation
    def create_temp(self) -> tuple[str, "hashlib._Hash"]:
        path = os.path.join(self.tmp_dir, TMP_PREFIX + uuid.uuid4().hex)
        return path, hashlib.sha256()

    def commit(self, name: str, request_id: str, temp_path: str, digest: str,
               limit: int, expected_size: int) -> tuple[Snapshot, bool, bool]:
        """Validate *temp_path* and mount it.

        Returns ``(snapshot, replayed, created)``.  Raises ZipReject when the
        package is invalid (nothing is changed and no publish number is used)
        and Conflict when the request id was already used for different data.
        """
        try:
            archive = validate(temp_path, limit)
        except ZipReject:
            self._discard(temp_path)
            raise
        except BaseException:
            self._discard(temp_path)
            raise
        real_size = os.path.getsize(temp_path)
        if real_size != expected_size:
            self._discard(temp_path)
            raise ZipReject("truncated", "uploaded body length does not match", real_size)
        if digest and not self._digest_matches(temp_path, digest):
            self._discard(temp_path)
            raise ZipReject("truncated", "upload checksum mismatch", 0)

        request_key = name + "\x00" + request_id
        fingerprint = "%s:%d" % (digest, limit)
        with self.lock:
            prior = self.requests.get(request_key)
            if prior is not None:
                self._discard(temp_path)
                if prior.get("fingerprint") != fingerprint:
                    raise Conflict(
                        "request id %r was already used for different data" % request_id
                    )
                # The replay reports the outcome recorded for the original
                # request, even if the mount has been swapped or removed since.
                pid = str(prior["package_id"])
                entries: tuple[dict, ...] = ()
                current = self.mounts.get(name)
                if current is not None and current.package_id == pid:
                    entries = current.entries
                elif os.path.isfile(self.package_path(pid)):
                    try:
                        entries = tuple(e.record for e in parse(self.package_path(pid)).entries)
                    except ZipReject:
                        entries = ()
                return (
                    Snapshot(
                        name,
                        int(prior["version"]),
                        pid,
                        int(prior.get("package_size", 0)),
                        str(prior.get("created", "")),
                        request_id,
                        entries,
                    ),
                    True,
                    False,
                )

            existing = self.mounts.get(name)
            created = existing is None

            blob = self.package_path(digest)
            if os.path.isfile(blob):
                self._discard(temp_path)
            else:
                # The upload was already fsynced to a temp file; rename it into
                # place and make the directory entry durable before the state
                # that references it is written.
                os.replace(temp_path, blob)
                self._fsync_dir(self.packages_dir)

            version = self.generation + 1
            snap = Snapshot(
                name=name,
                version=version,
                package_id=digest,
                package_size=real_size,
                created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                request_id=request_id,
                entries=tuple(e.record for e in archive.entries),
            )
            self.mounts[name] = snap
            self.generation = version
            self.requests[request_key] = {
                "fingerprint": fingerprint,
                "version": version,
                "package_id": digest,
                "package_size": real_size,
                "created": snap.created,
            }
            try:
                self._write_state()
            except BaseException:
                # Roll back in-memory state so callers never observe an
                # uncommitted publish number, then let the error surface.
                if existing is None:
                    self.mounts.pop(name, None)
                else:
                    self.mounts[name] = existing
                self.requests.pop(request_key, None)
                self.generation = version - 1
                raise
            self._gc_locked()
            return snap, False, created

    @staticmethod
    def _digest_matches(path: str, expected: str) -> bool:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest() == expected

    def _discard(self, path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    def unmount(self, name: str) -> None:
        with self.lock:
            if name not in self.mounts:
                raise NotFound("mount %r does not exist" % name)
            previous = self.mounts.pop(name)
            try:
                self._write_state()
            except BaseException:
                self.mounts[name] = previous
                raise
            self._gc_locked()

    # ---------------------------------------------------------------- reader
    def acquire(self, name: str, path: str | None):
        """Pin a mount (or the current package) and return (snapshot, file, record).

        ``path`` selects a file inside the archive.  The returned file object
        is positioned at the start of the entry data and is safe to read while
        the mount is swapped or unmounted.
        """
        with self.lock:
            snap = self.mounts.get(name)
            if snap is None:
                raise NotFound("mount %r does not exist" % name)
            record = None
            if path is not None:
                record = next((e for e in snap.entries if e["name"] == path), None)
                if record is None or record["dir"]:
                    raise NotFound("file %r does not exist" % path)
            package = self.package_path(snap.package_id)
            try:
                f = open(package, "rb")
            except OSError:
                raise NotFound("package for mount %r is unavailable" % name) from None
            self._pins[snap.package_id] = self._pins.get(snap.package_id, 0) + 1
            return snap, f, record

    def release(self, package_id: str) -> None:
        with self.lock:
            count = self._pins.get(package_id, 0) - 1
            if count <= 0:
                self._pins.pop(package_id, None)
                self._gc_locked()
            else:
                self._pins[package_id] = count
