"""Compact, shareable, serializable index of a validated ZIP package.

A package mounted in several places carries exactly one :class:`PackageIndex`;
mounts only reference it.  Per-entry cost is a handful of fixed-width array
slots plus the UTF-8 path bytes, so an archive with tens of thousands of
small files costs a few MiB regardless of how many mounts point at it, and
the cost never grows with the (un)compressed byte volume.

The index also serializes to a zlib-compressed sidecar (``<sha>.idx``).  When
a package is unmounted but a request id still references it, the blob is
reclaimed and only this sidecar remains, which is enough to replay the
original publish number and the full file listing without keeping package
bytes on the volume.
"""

from __future__ import annotations

import array
import re
import struct
import zlib

MAGIC = b"MVIX1\n"
_RECORD = struct.Struct("<HBBIIII")  # name len, dir, method, crc, csize, usize, doff
_MAX_NAME = 0xFFFF

# ASCII control bytes, quote and backslash are the only bytes a JSON string
# must escape; bytes >= 0x80 are valid UTF-8 and pass through untouched.
_ESCAPE_RE = re.compile(rb'[\x00-\x1f"\\]')
_ESCAPE_MAP = {
    b'"': b'\\"', b"\\": b"\\\\", b"\b": b"\\b", b"\f": b"\\f",
    b"\n": b"\\n", b"\r": b"\\r", b"\t": b"\\t",
}


def _json_escape(raw: bytes) -> str:
    """Escape a UTF-8 byte string for embedding inside a JSON string.

    The regex scan runs in C; the common case (printable ASCII plus raw
    multibyte UTF-8) copies with no per-byte Python loop.
    """
    if not _ESCAPE_RE.search(raw):
        return raw.decode("utf-8")
    pieces = []
    last = 0
    for m in _ESCAPE_RE.finditer(raw):
        pieces.append(raw[last:m.start()])
        b = m.group(0)
        pieces.append(_ESCAPE_MAP.get(b, ("\\u%04x" % b[0]).encode("ascii")))
        last = m.end()
    pieces.append(raw[last:])
    return b"".join(pieces).decode("utf-8")


class PackageIndex:
    __slots__ = (
        "count", "total_uncompressed", "names_blob", "name_start",
        "order", "is_dir", "method", "crc32", "csize", "usize",
        "data_offset",
    )

    def __init__(self) -> None:
        self.count = 0
        self.total_uncompressed = 0
        self.names_blob = b""
        self.name_start = array.array("I")
        self.order = array.array("I")
        self.is_dir = bytearray()
        self.method = bytearray()
        self.crc32 = array.array("I")
        self.csize = array.array("I")
        self.usize = array.array("I")
        self.data_offset = array.array("I")

    # ------------------------------------------------------------------ build
    @classmethod
    def from_archive(cls, archive) -> "PackageIndex":
        """Build an index from a ``zipcheck.Archive`` (central-directory order)."""
        idx = cls()
        entries = archive.entries
        n = len(entries)
        idx.count = n
        idx.total_uncompressed = int(getattr(archive, "total_uncompressed", 0) or 0)

        raws = [e.name.encode("utf-8") for e in entries]
        starts = array.array("I")
        total_name_bytes = sum(len(r) + 1 for r in raws)
        blob = bytearray(total_name_bytes)
        pos = 0
        for i, e in enumerate(entries):
            raw = raws[i]
            if len(raw) > _MAX_NAME:
                raise ValueError("entry name too long for the compact index")
            starts.append(pos)
            blob[pos:pos + len(raw)] = raw
            pos += len(raw) + 1  # NUL separator
            idx.is_dir.append(1 if e.is_dir else 0)
            idx.method.append(e.method & 0xFF)
            idx.crc32.append(e.crc32 & 0xFFFFFFFF)
            idx.csize.append(e.csize & 0xFFFFFFFF)
            idx.usize.append(e.usize & 0xFFFFFFFF)
            idx.data_offset.append(e.data_offset & 0xFFFFFFFF)
        starts.append(pos)
        idx.names_blob = bytes(blob)
        idx.name_start = starts

        # Sorted permutation for O(log n) name lookup without a heavy dict;
        # sort on the already-materialized raw names to avoid re-slicing.
        idx.order = array.array(
            "I", sorted(range(n), key=raws.__getitem__)
        )
        return idx

    def name_bytes(self, i: int) -> bytes:
        end = self.name_start[i + 1] - 1  # strip the NUL separator
        return self.names_blob[self.name_start[i]:end]

    def _name_bytes(self, i: int) -> bytes:
        return self.name_bytes(i)

    def name(self, i: int) -> str:
        return self.name_bytes(i).decode("utf-8")

    # ----------------------------------------------------------------- lookup
    def find(self, raw_name: bytes) -> int:
        """Return the entry index for *raw_name*, or ``-1`` if absent."""
        lo, hi = 0, self.count
        while lo < hi:
            mid = (lo + hi) >> 1
            k = self.order[mid]
            if self.name_bytes(k) < raw_name:
                lo = mid + 1
            else:
                hi = mid
        if lo < self.count:
            k = self.order[lo]
            if self.name_bytes(k) == raw_name:
                return k
        return -1

    # -------------------------------------------------------------- listings
    def query(self, prefix: bytes = b"", needle: bytes = b"",
              offset: int = 0, limit: int | None = None,
              include_dirs: bool = False) -> tuple[int, list[int]]:
        """Filter entries in archive order.  Returns ``(matched, page)``."""
        matched = 0
        page: list[int] = []
        for i in range(self.count):
            if not include_dirs and self.is_dir[i]:
                continue
            nm = self.name_bytes(i)
            if prefix and not nm.startswith(prefix):
                continue
            if needle and needle not in nm:
                continue
            if matched >= offset and (limit is None or len(page) < limit):
                page.append(i)
            matched += 1
        return matched, page

    def file_count(self) -> int:
        return self.count - sum(self.is_dir)

    def record(self, i: int) -> dict:
        return {
            "name": self.name(i),
            "dir": bool(self.is_dir[i]),
            "method": int(self.method[i]),
            "crc32": int(self.crc32[i]),
            "size": int(self.usize[i]),
            "compressed_size": int(self.csize[i]),
            "offset": int(self.data_offset[i]),
        }

    def records_json(self, indexes, skip_dirs: bool = True) -> str:
        """Serialize many records straight from the compact columns.

        Names are stored as UTF-8 bytes already, so no per-entry decoding is
        needed; only JSON's mandatory escapes are applied.  This is the hot
        path for full ``/files`` listings with tens of thousands of entries.
        """
        parts: list[str] = []
        for i in indexes:
            if skip_dirs and self.is_dir[i]:
                continue
            nm = self.name_bytes(i)
            if parts:
                parts.append(",")
            parts.append(
                '{"name":"%s","dir":%s,"method":%d,"crc32":%d,"size":%d,'
                '"compressed_size":%d,"offset":%d}' % (
                    _json_escape(nm),
                    "true" if self.is_dir[i] else "false",
                    self.method[i], self.crc32[i], self.usize[i],
                    self.csize[i], self.data_offset[i],
                )
            )
        return "".join(parts)

    # ------------------------------------------------------------- serialize
    def dump(self) -> bytes:
        """Serialize to a compressed self-describing sidecar blob.

        Level 1 keeps repetitive path names small (the sidecar must stay tiny
        enough to preserve the 1.15x disk bound) while avoiding the CPU cost of
        maximum compression on every first publish.
        """
        parts = [struct.pack("<IQ", self.count,
                            self.total_uncompressed & 0xFFFFFFFFFFFFFFFF)]
        append = parts.append
        for i in range(self.count):
            nm = self.name_bytes(i)
            append(_RECORD.pack(
                len(nm), self.is_dir[i], self.method[i],
                self.crc32[i], self.csize[i], self.usize[i], self.data_offset[i],
            ))
            append(nm)
        return MAGIC + zlib.compress(b"".join(parts), 1)

    @classmethod
    def load(cls, blob: bytes) -> "PackageIndex":
        if not blob.startswith(MAGIC):
            raise ValueError("bad package index sidecar magic")
        data = zlib.decompress(blob[len(MAGIC):])
        idx = cls()
        pos = 0
        count, total = struct.unpack_from("<IQ", data, pos)
        pos += 12
        idx.count = count
        idx.total_uncompressed = total

        chunks: list[bytes] = []
        starts = array.array("I")
        cursor = 0
        for _ in range(count):
            name_len, is_dir, method, crc, csize, usize, doff = _RECORD.unpack_from(
                data, pos
            )
            pos += _RECORD.size
            nm = data[pos:pos + name_len]
            if len(nm) != name_len:
                raise ValueError("truncated package index sidecar")
            pos += name_len
            starts.append(cursor)
            chunks.append(nm)
            chunks.append(b"\x00")
            cursor += name_len + 1
            idx.is_dir.append(is_dir)
            idx.method.append(method)
            idx.crc32.append(crc)
            idx.csize.append(csize)
            idx.usize.append(usize)
            idx.data_offset.append(doff)
        starts.append(cursor)
        if pos != len(data):
            raise ValueError("trailing bytes in package index sidecar")
        idx.names_blob = b"".join(chunks)
        idx.name_start = starts
        idx.order = array.array(
            "I", sorted(range(count), key=idx._name_bytes)
        )
        return idx
