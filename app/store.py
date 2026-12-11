"""Crash-safe volume storage, publish numbering and shared package indexes.

Layout under ``VOLUME_ROOT``::

    state.json            committed mount table, request log and publish counter
    packages/<sha>.zip    immutable, content-addressed validated package blobs
    packages/<sha>.idx    compressed entry sidecar (kept after blob reclamation
                          so a request id can still replay its full listing)
    tmp/                  in-progress uploads (swept at startup)

Durability order: package blob fsync -> index sidecar fsync -> atomic
``state.json`` replace.  A hard kill therefore never exposes an uncommitted
mount; on restart only confirmed state is rebuilt and orphans are swept.

Memory model: every distinct package owns one compact
:class:`~index.PackageIndex` (fixed-width arrays plus one shared names blob);
mounts merely reference it.  Mount summaries and status are O(number of
mounts), never O(number of files).  Reclaiming a package blob leaves only its
small sidecar, which bounds the volume at the in-use package set.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
import zlib
from dataclasses import dataclass

from index import PackageIndex
from zipcheck import ZipReject, parse, validate_archive

STATE_VERSION = 2
TMP_PREFIX = "upload-"


@dataclass(frozen=True)
class Mount:
    name: str
    version: int
    package_id: str
    package_size: int
    created: str
    request_id: str


@dataclass(frozen=True)
class Snapshot:
    name: str
    version: int
    package_id: str
    package_size: int
    created: str
    request_id: str
    index: PackageIndex

    def files(self) -> list[dict]:
        return [
            self.index.record(i)
            for i in range(self.index.count)
            if not self.index.is_dir[i]
        ]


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
        self.mounts: dict[str, Mount] = {}
        self.requests: dict[str, dict] = {}
        # Shared, deduplicated indexes and read pins keyed by package id.
        self._indexes: dict[str, PackageIndex] = {}
        self._pins: dict[str, int] = {}
        self._vol_bytes: int | None = None
        self._load()
        self._sweep_startup()

    # ---------------------------------------------------------------- paths
    def package_path(self, package_id: str) -> str:
        return os.path.join(self.packages_dir, package_id + ".zip")

    def index_path(self, package_id: str) -> str:
        return os.path.join(self.packages_dir, package_id + ".idx")

    def _invalidate_vol_cache(self) -> None:
        self._vol_bytes = None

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
            # A half-written state must never take the service down; atomic
            # replace makes this nearly impossible in practice.
            return
        self.generation = int(data.get("generation", 0))
        self.requests = {str(k): dict(v) for k, v in data.get("requests", {}).items()}
        for name, rec in data.get("mounts", {}).items():
            pid = str(rec.get("package_id", ""))
            path = self.package_path(pid)
            if not pid or not os.path.isfile(path):
                continue
            try:
                index = self._load_index(pid, path)
            except ZipReject:
                continue
            self._indexes[pid] = index
            self.mounts[name] = Mount(
                name=name,
                version=int(rec["version"]),
                package_id=pid,
                package_size=int(rec.get("package_size", os.path.getsize(path))),
                created=str(rec.get("created", "")),
                request_id=str(rec.get("request_id", "")),
            )
            self.generation = max(self.generation, int(rec["version"]))

    def _load_index(self, pid: str, blob_path: str) -> PackageIndex:
        """Prefer the durable sidecar; otherwise parse headers (no inflation)."""
        side = self.index_path(pid)
        if os.path.isfile(side):
            try:
                with open(side, "rb") as f:
                    return PackageIndex.load(f.read())
            except (OSError, ValueError, zlib.error):
                pass
        archive = parse(blob_path)
        index = PackageIndex.from_archive(archive)
        self._write_index_sidecar(pid, index)
        return index

    def _write_state(self) -> None:
        data = {
            "format": STATE_VERSION,
            "generation": self.generation,
            "mounts": {
                name: {
                    "version": m.version,
                    "package_id": m.package_id,
                    "package_size": m.package_size,
                    "created": m.created,
                    "request_id": m.request_id,
                }
                for name, m in self.mounts.items()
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
        self._invalidate_vol_cache()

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

    def _write_index_sidecar(self, pid: str, index: PackageIndex) -> None:
        path = self.index_path(pid)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, index.dump())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        self._fsync_dir(self.packages_dir)
        self._invalidate_vol_cache()

    def _sweep_startup(self) -> None:
        with self.lock:
            for name in os.listdir(self.tmp_dir):
                try:
                    os.unlink(os.path.join(self.tmp_dir, name))
                except OSError:
                    pass
            for name in os.listdir(self.packages_dir):
                if name.endswith(".tmp"):
                    try:
                        os.unlink(os.path.join(self.packages_dir, name))
                    except OSError:
                        pass
            self._gc_locked()

    # --------------------------------------------------------------------- GC
    def _history_pids(self) -> set[str]:
        return {str(r.get("package_id", "")) for r in self.requests.values()}

    def _ensure_sidecar_locked(self, pid: str) -> None:
        """Materialize the replay sidecar for *pid* if not already on disk.

        Reuses the live in-memory index when available, otherwise parses the
        blob's headers (no inflation), so the cost is paid only at reclamation.
        """
        side = self.index_path(pid)
        if os.path.isfile(side):
            return
        index = self._indexes.get(pid)
        if index is None:
            index = PackageIndex.from_archive(parse(self.package_path(pid)))
        self._write_index_sidecar(pid, index)

    def _gc_locked(self) -> None:
        """Reclaim blobs without mounts, pins or history; keep sidecars while
        the request log still references the package (needed for replay)."""
        if not os.path.isdir(self.packages_dir):
            return
        live_blobs = {m.package_id for m in self.mounts.values()}
        history = self._history_pids()
        changed = False
        for fname in os.listdir(self.packages_dir):
            path = os.path.join(self.packages_dir, fname)
            if fname.endswith(".zip"):
                pid = fname[:-4]
                if pid in live_blobs or self._pins.get(pid, 0) > 0:
                    continue
                try:
                    if pid in history:
                        # Preserve the replay listing before releasing bytes.
                        self._ensure_sidecar_locked(pid)
                    os.unlink(path)
                    changed = True
                except OSError:
                    pass
            elif fname.endswith(".idx"):
                pid = fname[:-4]
                if pid in history or pid in live_blobs:
                    continue
                try:
                    os.unlink(path)
                    changed = True
                except OSError:
                    pass
        if changed:
            self._invalidate_vol_cache()

    # ---------------------------------------------------------------- counters
    def volume_bytes(self) -> int:
        with self.lock:
            if self._vol_bytes is not None:
                return self._vol_bytes
            total = 0
            for base, _dirs, files in os.walk(self.root):
                for fname in files:
                    try:
                        total += os.path.getsize(os.path.join(base, fname))
                    except OSError:
                        pass
            self._vol_bytes = total
            return total

    def active_bytes(self) -> int:
        with self.lock:
            return sum(m.package_size for m in self.mounts.values())

    def unique_bytes(self) -> int:
        with self.lock:
            return self._unique_bytes_locked()

    def _unique_bytes_locked(self) -> int:
        seen: set[str] = set()
        total = 0
        for m in self.mounts.values():
            if m.package_id not in seen:
                seen.add(m.package_id)
                total += m.package_size
        return total

    # ---------------------------------------------------------------- listings
    def list_mounts(self, expand: bool = False) -> list[dict]:
        with self.lock:
            out = []
            active = self._active_bytes_locked()
            volume = self.volume_bytes()
            unique = self._unique_bytes_locked()
            for name in sorted(self.mounts):
                m = self.mounts[name]
                index = self._indexes[m.package_id]
                item = self._summary_locked(m, index, active, volume, unique)
                if expand:
                    item["files"] = [index.record(i) for i in range(index.count)]
                out.append(item)
            return out

    def status(self) -> dict:
        with self.lock:
            return {
                "generation": self.generation,
                "mounts": [
                    self._mount_summary(self.mounts[name])
                    for name in sorted(self.mounts)
                ],
                "active_bytes": self._active_bytes_locked(),
                "unique_bytes": self._unique_bytes_locked(),
                "volume_bytes": self.volume_bytes(),
            }

    def _active_bytes_locked(self) -> int:
        return sum(m.package_size for m in self.mounts.values())

    def _summary_locked(self, m: Mount, index: PackageIndex,
                        active: int, volume: int, unique: int) -> dict:
        return {
            "name": m.name,
            "version": m.version,
            "package_id": m.package_id,
            "package_size": m.package_size,
            "created": m.created,
            "request_id": m.request_id,
            "file_count": index.file_count(),
            "entry_count": index.count,
            "total_uncompressed": index.total_uncompressed,
            "active_bytes": active,
            "unique_bytes": unique,
            "volume_bytes": volume,
        }

    def _mount_summary(self, m: Mount) -> dict:
        index = self._indexes[m.package_id]
        return {
            "name": m.name,
            "version": m.version,
            "package_id": m.package_id,
            "package_size": m.package_size,
            "created": m.created,
            "request_id": m.request_id,
            "file_count": index.file_count(),
            "entry_count": index.count,
            "total_uncompressed": index.total_uncompressed,
        }

    def query_files(self, name: str, prefix: bytes, needle: bytes,
                    offset: int, limit: int | None,
                    include_dirs: bool) -> tuple[Mount, PackageIndex, int, list[int]]:
        with self.lock:
            m = self.mounts.get(name)
            if m is None:
                raise NotFound("mount %r does not exist" % name)
            index = self._indexes[m.package_id]
            matched, page = index.query(prefix, needle, offset, limit, include_dirs)
            return m, index, matched, page

    def mount_snapshot(self, name: str) -> Snapshot:
        with self.lock:
            m = self.mounts.get(name)
            if m is None:
                raise NotFound("mount %r does not exist" % name)
            return Snapshot(
                name=m.name, version=m.version, package_id=m.package_id,
                package_size=m.package_size, created=m.created,
                request_id=m.request_id, index=self._indexes[m.package_id],
            )

    # -------------------------------------------------------------- mutation
    def create_temp(self) -> tuple[str, "hashlib._Hash"]:
        self._invalidate_vol_cache()
        path = os.path.join(self.tmp_dir, TMP_PREFIX + uuid.uuid4().hex)
        return path, hashlib.sha256()

    def commit(self, name: str, request_id: str, temp_path: str, digest: str,
               limit: int, expected_size: int) -> tuple[Snapshot, bool, bool]:
        """Validate *temp_path* and publish it under *name*.

        Returns ``(snapshot, replayed, created)``.  Raises :class:`ZipReject`
        for invalid packages (nothing changes, no publish number is consumed)
        and :class:`Conflict` when the request id was already used for
        different content or a different decompression limit.
        """
        request_key = name + "\x00" + request_id
        fingerprint = "%s:%d" % (digest, limit)
        with self.lock:
            prior = self.requests.get(request_key)
            if prior is not None:
                # Request-id semantics win over per-request limits: a replay
                # with a different fingerprint is always a 409 and never
                # consumes a publish number.
                self._discard(temp_path)
                if prior.get("fingerprint") != fingerprint:
                    raise Conflict(
                        "request id %r was already used with different content "
                        "or a different decompression limit" % request_id
                    )
                return self._replay_locked(name, request_id, prior), True, False

            blob = self.package_path(digest)
            blob_present = os.path.isfile(blob)
            known_index = self._indexes.get(digest)
            if known_index is None and blob_present and os.path.isfile(self.index_path(digest)):
                try:
                    with open(self.index_path(digest), "rb") as f:
                        known_index = PackageIndex.load(f.read())
                except (OSError, ValueError, zlib.error):
                    known_index = None

            # Content-addressed blob already validated and indexed: no parse,
            # no inflation, no index rebuild.  The per-request budget is still
            # enforced against the recorded real uncompressed total.
            if blob_present and known_index is not None:
                self._discard(temp_path)
                if known_index.total_uncompressed > limit:
                    raise ZipReject(
                        "limit_exceeded",
                        "declared uncompressed size exceeds the decompression limit",
                        0,
                    )
                reuse_index = known_index
                head_only = None
            else:
                reuse_index = None

        if reuse_index is None:
            # Unknown content: header parse for structural 422s and the
            # declared-size budget, then full inflation of every entry.
            try:
                head_only = parse(temp_path)
            except ZipReject:
                self._discard(temp_path)
                raise
            except BaseException:
                self._discard(temp_path)
                raise
            real_size = os.path.getsize(temp_path)
            if real_size != expected_size:
                self._discard(temp_path)
                raise ZipReject(
                    "truncated", "uploaded body length does not match", real_size
                )
            if not self._digest_matches(temp_path, digest):
                self._discard(temp_path)
                raise ZipReject("truncated", "upload checksum mismatch", 0)
            try:
                declared_total = sum(e.usize for e in head_only.entries)
                if declared_total > limit:
                    self._discard(temp_path)
                    raise ZipReject(
                        "limit_exceeded",
                        "declared uncompressed size exceeds the decompression limit",
                        head_only.entries[0].data_offset
                        if head_only.entries else 0,
                    )
                archive = validate_archive(head_only, temp_path, limit)
            except ZipReject:
                self._discard(temp_path)
                raise
            except BaseException:
                self._discard(temp_path)
                raise
        else:
            archive = None

        real_size = os.path.getsize(blob) if reuse_index is not None else os.path.getsize(temp_path)

        with self.lock:
            existing = self.mounts.get(name)
            created = existing is None
            if os.path.isfile(blob):
                self._discard(temp_path)
            else:
                # Upload was already fsynced to a temp file; move it into place
                # and make the directory entry durable before referencing it.
                os.replace(temp_path, blob)
                self._fsync_dir(self.packages_dir)

            if reuse_index is not None:
                index = reuse_index
            else:
                index = PackageIndex.from_archive(archive)
            self._indexes[digest] = index
            # Persist the compact sidecar on first introduction so that a later
            # identical upload (any mount) can reuse the validated index without
            # re-inflating, and replay keeps working after blob reclamation.
            if not os.path.isfile(self.index_path(digest)):
                self._write_index_sidecar(digest, index)

            version = self.generation + 1
            created_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            mount = Mount(
                name=name, version=version, package_id=digest,
                package_size=real_size, created=created_iso, request_id=request_id,
            )
            self.mounts[name] = mount
            self.generation = version
            self.requests[request_key] = {
                "fingerprint": fingerprint,
                "version": version,
                "package_id": digest,
                "package_size": real_size,
                "created": created_iso,
            }
            try:
                self._write_state()
            except BaseException:
                # Roll back the in-memory publish so callers never observe an
                # uncommitted generation.
                if existing is None:
                    self.mounts.pop(name, None)
                else:
                    self.mounts[name] = existing
                self.requests.pop(request_key, None)
                self.generation = version - 1
                raise
            self._gc_locked()
            return Snapshot(
                mount.name, mount.version, mount.package_id,
                mount.package_size, mount.created, mount.request_id, index,
            ), False, created

    def _replay_locked(self, name: str, request_id: str, prior: dict) -> Snapshot:
        """Rebuild the original publish outcome, even after an unmount/GC."""
        pid = str(prior["package_id"])
        index = self._indexes.get(pid)
        if index is None:
            blob = self.package_path(pid)
            side = self.index_path(pid)
            if os.path.isfile(side):
                with open(side, "rb") as f:
                    index = PackageIndex.load(f.read())
            elif os.path.isfile(blob):
                index = self._load_index(pid, blob)
            else:
                # Defensive: state and sidecar disagree. Keep the replay
                # contract on publish numbers while reporting an empty list.
                index = PackageIndex()
        current = self.mounts.get(name)
        if current is not None and current.package_id == pid:
            mount = current
        else:
            mount = Mount(
                name=name,
                version=int(prior["version"]),
                package_id=pid,
                package_size=int(prior.get("package_size", 0)),
                created=str(prior.get("created", "")),
                request_id=request_id,
            )
        return Snapshot(
            mount.name, mount.version, mount.package_id, mount.package_size,
            mount.created, mount.request_id, index,
        )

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

    @staticmethod
    def _discard(path: str) -> None:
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
            # Drop the heavy in-memory index when nothing else references it;
            # the sidecar keeps the replay listing available.
            if not any(m.package_id == previous.package_id for m in self.mounts.values()):
                self._indexes.pop(previous.package_id, None)
            self._gc_locked()

    # ---------------------------------------------------------------- reader
    def acquire(self, name: str, path: str | None):
        """Pin a package and return ``(snapshot, file, record)``.

        The open handle keeps the blob readable through hot swaps and
        unmounts; GC cannot remove a pinned package until it is released.
        """
        with self.lock:
            m = self.mounts.get(name)
            if m is None:
                raise NotFound("mount %r does not exist" % name)
            index = self._indexes[m.package_id]
            record = None
            if path is not None:
                i = index.find(path.encode("utf-8"))
                if i < 0 or index.is_dir[i]:
                    raise NotFound("file %r does not exist" % path)
                record = index.record(i)
            package = self.package_path(m.package_id)
            try:
                f = open(package, "rb")
            except OSError:
                raise NotFound(
                    "package for mount %r is unavailable" % name
                ) from None
            self._pins[m.package_id] = self._pins.get(m.package_id, 0) + 1
            snap = Snapshot(
                m.name, m.version, m.package_id, m.package_size,
                m.created, m.request_id, index,
            )
            return snap, f, record

    def release(self, package_id: str) -> None:
        with self.lock:
            count = self._pins.get(package_id, 0) - 1
            if count <= 0:
                self._pins.pop(package_id, None)
                self._gc_locked()
            else:
                self._pins[package_id] = count
