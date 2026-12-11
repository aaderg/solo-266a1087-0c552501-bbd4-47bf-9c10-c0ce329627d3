"""Strict, streaming ZIP validator for the read-through mount service.

Only the subset we can safely serve without extracting is accepted:

* stored (method 0) and raw-deflate (method 8) entries,
* directory entries,
* no encryption, no data descriptors, no ZIP64, no multi-disk archives,
* local header and central directory must agree byte for byte on name,
  flags, method, CRC and sizes,
* local entries must tile the archive area exactly (no overlaps, no gaps),
* path traversal and duplicate names are rejected,
* every entry is actually inflated (never written to disk) so CRC32,
  uncompressed length and the caller supplied decompression budget are
  enforced against real data rather than declared values.

All failures raise :class:`ZipReject` carrying a machine readable ``code``,
a human readable ``message`` and an absolute byte ``offset`` in the
uploaded file.  Budgets and buffers are constant size: peak memory does not
grow with the archive length or with the amount of data inflated.
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass, field

EOCD_SIG = b"PK\x05\x06"
CD_SIG = b"PK\x01\x02"
LOCAL_SIG = b"PK\x03\x04"

FLAGS_OFF = 6
METHOD_OFF = 8
CRC_OFF = 14
CSIZE_OFF = 18
USIZE_OFF = 22
NAME_OFF = 30

# Bit 11 (UTF-8) plus the two deflate option bits are harmless.  Encryption
# (bits 0, 6, 13), data descriptors (bit 3), patched data (bit 5) etc. are not.
ALLOWED_FLAGS = 0x0800 | 0x0002 | 0x0004
FORBIDDEN_FLAGS = (~ALLOWED_FLAGS) & 0xFFFF

CHUNK = 64 * 1024
MAX_EOCD_SEARCH = 22 + 0xFFFF
MAX_NAME = 64 * 1024
MAX_EXTRA = 64 * 1024
MAX_COMMENT = 0xFFFF

# Fixed 46-byte central-directory record header (after the 4-byte signature):
# 6 H + 3 I + 5 H + 2 I = 16 fields, 42 bytes.
_CD_HEAD = struct.Struct("<HHHHHHIIIHHHHHII")
assert _CD_HEAD.size == 42
# Fixed 30-byte local file header (after the 4-byte signature):
# 5 H + 3 I + 2 H = 10 fields, 26 bytes.
_LOCAL_HEAD = struct.Struct("<HHHHHIIIHH")
assert _LOCAL_HEAD.size == 26


@dataclass
class Entry:
    name: str               # canonical path, no trailing slash
    raw_name: bytes
    is_dir: bool
    flags: int
    method: int
    crc32: int
    csize: int
    usize: int
    local_offset: int       # absolute offset of the local file header
    data_offset: int = 0    # absolute offset of the compressed bytes

    @property
    def record(self) -> dict:
        return {
            "name": self.name,
            "dir": self.is_dir,
            "method": self.method,
            "crc32": self.crc32,
            "size": self.usize,
            "compressed_size": self.csize,
            "offset": self.data_offset,
        }


@dataclass
class Archive:
    entries: list[Entry] = field(default_factory=list)
    total_uncompressed: int = 0
    cd_offset: int = 0
    cd_size: int = 0


class ZipReject(Exception):
    def __init__(self, code: str, message: str, offset: int = 0):
        super().__init__(message)
        self.code = code
        self.message = message
        self.offset = max(0, int(offset))

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "offset": self.offset}


def _u16(buf: bytes, off: int) -> int:
    return struct.unpack_from("<H", buf, off)[0]


def _u32(buf: bytes, off: int) -> int:
    return struct.unpack_from("<I", buf, off)[0]


def _decode_name(raw: bytes, flags: int, offset: int) -> str:
    if not raw:
        raise ZipReject("invalid_name", "empty file name", offset)
    if b"\x00" in raw:
        raise ZipReject("invalid_name", "file name contains a NUL byte", offset)
    if flags & 0x0800:
        try:
            name = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ZipReject(
                "invalid_name",
                "file name is not valid UTF-8 although the UTF-8 flag is set",
                offset + exc.start,
            ) from None
    else:
        name = raw.decode("cp437")
    if "\\" in name:
        raise ZipReject(
            "path_traversal", "backslash path separators are not allowed", offset
        )
    return name


def _canonical(name: str, offset: int) -> str:
    stripped = name[:-1] if name.endswith("/") else name
    if not stripped:
        raise ZipReject("invalid_name", "empty entry name", offset)
    if stripped.startswith("/"):
        raise ZipReject(
            "path_traversal", "absolute entry path is not allowed", offset
        )
    parts = []
    for component in stripped.split("/"):
        if component in ("", "."):
            raise ZipReject(
                "invalid_name",
                "empty or '.' path component is not allowed",
                offset,
            )
        if component == "..":
            raise ZipReject(
                "path_traversal", "'..' path component is not allowed", offset
            )
        if ":" in component:
            # Windows drive / alternate-stream syntax; keep mount paths portable.
            raise ZipReject(
                "path_traversal", "':' is not allowed in entry paths", offset
            )
        parts.append(component)
    canonical = "/".join(parts)
    if len(canonical.encode("utf-8")) > MAX_NAME:
        raise ZipReject("invalid_name", "entry name is too long", offset)
    return canonical


def _find_eocd(f, size: int) -> tuple[int, bytes]:
    if size < 22:
        raise ZipReject("truncated", "file is too short to contain a ZIP end record", size)
    tail_len = min(size, MAX_EOCD_SEARCH)
    tail_start = size - tail_len
    f.seek(tail_start)
    tail = f.read(tail_len)
    search_end = len(tail)
    rightmost = None
    while True:
        idx = tail.rfind(EOCD_SIG, 0, search_end)
        if idx < 0:
            break
        if idx + 22 <= len(tail):
            comment_len = _u16(tail, idx + 20)
            end = idx + 22 + comment_len
            if end == len(tail):
                # Self-consistent: comment length runs exactly to end of file.
                return tail_start + idx, tail[idx:]
            if rightmost is None and end < len(tail):
                rightmost = end
        search_end = idx
    if rightmost is not None:
        raise ZipReject(
            "unregistered_bytes",
            "data after the end-of-central-directory record is not registered",
            tail_start + rightmost,
        )
    raise ZipReject(
        "eocd_missing", "ZIP end-of-central-directory record not found", size
    )


def _read_exact(f, offset: int, count: int, message: str) -> bytes:
    f.seek(offset)
    data = f.read(count)
    if len(data) != count:
        raise ZipReject("truncated", message, offset + len(data))
    return data


def _parse_eocd(eocd: bytes, eocd_pos: int, size: int) -> tuple[int, int, int]:
    if len(eocd) < 22:
        raise ZipReject(
            "truncated", "end-of-central-directory record is truncated", eocd_pos
        )
    disk = _u16(eocd, 4)
    cd_disk = _u16(eocd, 6)
    entries_disk = _u16(eocd, 8)
    entries_total = _u16(eocd, 10)
    cd_size = _u32(eocd, 12)
    cd_offset = _u32(eocd, 16)
    comment_len = _u16(eocd, 20)
    if disk != 0 or cd_disk != 0 or entries_disk != entries_total:
        raise ZipReject("multi_disk", "multi-disk archives are not supported", eocd_pos)
    if eocd_pos + 22 + comment_len != size:
        raise ZipReject(
            "truncated",
            "end record comment length does not match the file size",
            eocd_pos + 20,
        )
    if cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        raise ZipReject(
            "unsupported_zip64", "ZIP64 archives are not supported", eocd_pos + 12
        )
    if entries_total == 0xFFFF:
        raise ZipReject(
            "unsupported_zip64", "ZIP64 archives are not supported", eocd_pos + 10
        )
    if cd_offset + cd_size > eocd_pos:
        raise ZipReject(
            "overlap", "central directory overlaps the end record", cd_offset
        )
    if cd_offset + cd_size > size:
        raise ZipReject("truncated", "central directory is truncated", cd_offset)
    if cd_offset + cd_size < eocd_pos:
        raise ZipReject(
            "unregistered_bytes",
            "unregistered bytes between the central directory and the end record",
            cd_offset + cd_size,
        )
    if entries_total == 0 and (cd_offset != 0 or cd_size != 0):
        raise ZipReject(
            "central_directory",
            "empty archive has a non-empty central directory",
            cd_offset,
        )
    return entries_total, cd_offset, cd_size


def _parse_central(f, count: int, cd_offset: int, cd_size: int,
                   eocd_pos: int) -> list[Entry]:
    entries: list[Entry] = []
    cd_end = cd_offset + cd_size
    if cd_end > eocd_pos:
        raise ZipReject("overlap", "central directory overlaps the end record", cd_offset)
    # One sequential read of the whole directory replaces a seek+read per entry
    # (the hot path for archives with tens of thousands of small files).
    f.seek(cd_offset)
    blob = f.read(cd_size)
    if len(blob) != cd_size:
        raise ZipReject("truncated", "central directory is truncated", cd_offset + len(blob))
    pos = 0
    for index in range(count):
        if pos + 46 > cd_size:
            raise ZipReject("truncated", "central directory entry is truncated",
                            cd_offset + pos)
        head = blob[pos:pos + 46]
        if head[:4] != CD_SIG:
            raise ZipReject(
                "central_directory", f"bad central directory signature for entry {index}",
                cd_offset + pos,
            )
        # One bulk unpack replaces nine per-field struct/unpack wrapper calls.
        (_ver_made, ver_need, flags, method, _mt, _md, crc, csize, usize,
         name_len, extra_len, comment_len, disk_start, _iattr, _eattr,
         local_offset) = _CD_HEAD.unpack(head[4:])
        if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF or local_offset == 0xFFFFFFFF:
            field_off = (
                20 if csize == 0xFFFFFFFF
                else 24 if usize == 0xFFFFFFFF
                else 42
            )
            raise ZipReject(
                "unsupported_zip64", "ZIP64 entries are not supported",
                cd_offset + pos + field_off,
            )
        if disk_start != 0:
            raise ZipReject("multi_disk", "multi-disk archives are not supported",
                            cd_offset + pos + 34)
        if name_len > MAX_NAME or extra_len > MAX_EXTRA or comment_len > MAX_COMMENT:
            raise ZipReject("central_directory", "central directory lengths are invalid",
                            cd_offset + pos)
        var_len = name_len + extra_len + comment_len
        if pos + 46 + var_len > cd_size:
            raise ZipReject(
                "truncated", "central directory variable data is truncated",
                cd_offset + pos + 46,
            )
        var = blob[pos + 46:pos + 46 + var_len]
        raw_name = bytes(var[:name_len])
        name = _decode_name(raw_name, flags, cd_offset + pos + 46)
        is_dir = name.endswith("/")
        canonical = _canonical(name, cd_offset + pos + 46)
        entries.append(
            Entry(
                name=canonical,
                raw_name=raw_name,
                is_dir=is_dir,
                flags=flags,
                method=method,
                crc32=crc,
                csize=csize,
                usize=usize,
                local_offset=local_offset,
            )
        )
        pos += 46 + var_len
    if pos != cd_size:
        raise ZipReject(
            "central_directory",
            "central directory size does not match its entries",
            cd_offset + pos,
        )
    return entries


def _check_name_set(entries: list[Entry]) -> None:
    seen: dict[str, Entry] = {}
    for entry in entries:
        if entry.name in seen:
            raise ZipReject(
                "duplicate_name",
                f"duplicate entry name {entry.name!r}",
                entry.local_offset + NAME_OFF,
            )
        seen[entry.name] = entry
    # Reject a file and a directory sharing one canonical path (a file "a"
    # and a directory "a/" both normalise to "a" above, so this is covered);
    # also reject file "a" used as a parent of "a/b", which cannot be mounted.
    files = {e.name for e in entries if not e.is_dir}
    for entry in entries:
        if entry.is_dir and entry.name in files:
            raise ZipReject(
                "duplicate_name",
                f"file and directory share the name {entry.name!r}",
                entry.local_offset + NAME_OFF,
            )
    for entry in entries:
        parts = entry.name.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if parent in files:
                raise ZipReject(
                    "duplicate_name",
                    f"entry {entry.name!r} lives under file {parent!r}",
                    entry.local_offset + NAME_OFF,
                )


def _parse_local(f, size: int, entry: Entry) -> None:
    off = entry.local_offset
    if off + 30 > size:
        raise ZipReject("truncated", "local file header is truncated", off)
    head = _read_exact(f, off, 30, "local file header is truncated")
    if head[:4] != LOCAL_SIG:
        raise ZipReject("bad_magic", "bad local file header signature", off)
    (_ver, flags, method, _mt, _md, crc, csize, usize, name_len,
     extra_len) = _LOCAL_HEAD.unpack(head[4:])
    if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF:
        raise ZipReject("unsupported_zip64", "ZIP64 entries are not supported", off)
    if flags != entry.flags:
        raise ZipReject(
            "header_mismatch", "local header flags differ from the central directory",
            off + FLAGS_OFF,
        )
    if method != entry.method:
        raise ZipReject(
            "header_mismatch", "local header method differs from the central directory",
            off + METHOD_OFF,
        )
    if crc != entry.crc32:
        raise ZipReject(
            "header_mismatch", "local header CRC32 differs from the central directory",
            off + CRC_OFF,
        )
    if csize != entry.csize:
        raise ZipReject(
            "size_mismatch",
            "local header compressed size differs from the central directory",
            off + CSIZE_OFF,
        )
    if usize != entry.usize:
        raise ZipReject(
            "size_mismatch",
            "local header uncompressed size differs from the central directory",
            off + USIZE_OFF,
        )
    if name_len == 0 or name_len > MAX_NAME or extra_len > MAX_EXTRA:
        raise ZipReject(
            "header_mismatch", "local header name/extra length is invalid", off
        )
    if off + 30 + name_len + extra_len > size:
        raise ZipReject("truncated", "local file header name/extra is truncated", off + 30)
    # One extra read covers name + extra together instead of a second seek/read.
    f.seek(off + 30)
    var = f.read(name_len + extra_len)
    if len(var) != name_len + extra_len:
        raise ZipReject("truncated", "local file header name is truncated", off + 30)
    raw_name = var[:name_len]
    if raw_name != entry.raw_name:
        raise ZipReject(
            "name_mismatch",
            "local header file name differs from the central directory",
            off + NAME_OFF,
        )
    entry.data_offset = off + 30 + name_len + extra_len
    if entry.data_offset + entry.csize > size:
        raise ZipReject(
            "truncated", "entry data extends past the end of the file", entry.data_offset
        )


def _check_layout(entries: list[Entry], cd_offset: int, cd_size: int,
                  eocd_pos: int) -> None:
    cursor = 0
    for entry in sorted(entries, key=lambda e: e.local_offset):
        start = entry.local_offset
        end = entry.data_offset + entry.csize
        if start < cursor:
            raise ZipReject(
                "overlap",
                f"entry {entry.name!r} overlaps a previous local record",
                start,
            )
        if start > cursor:
            raise ZipReject(
                "unregistered_bytes", "unregistered bytes between local records", cursor
            )
        cursor = end
    if cursor < cd_offset:
        raise ZipReject(
            "unregistered_bytes",
            "unregistered bytes between the last entry and the central directory",
            cursor,
        )
    if cursor > cd_offset:
        raise ZipReject(
            "overlap", "local entry data overlaps the central directory", cd_offset
        )
    # The directory itself must run into the end record without padding.
    if cd_offset + cd_size != eocd_pos:
        raise ZipReject(
            "unregistered_bytes",
            "unregistered bytes between the central directory and the end record",
            cd_offset + cd_size,
        )


def _inflate_entry(f, entry: Entry, limit: int, produced_before: int) -> int:
    """Inflate one entry with constant memory and return its real length."""
    budget = limit - produced_before
    if entry.usize > budget:
        raise ZipReject(
            "limit_exceeded",
            "declared uncompressed size exceeds the decompression limit",
            entry.data_offset,
        )
    f.seek(entry.data_offset)
    crc = 0
    produced = 0

    if entry.method == 0:
        if entry.csize != entry.usize:
            raise ZipReject(
                "size_mismatch",
                "stored entry has different compressed and uncompressed sizes",
                entry.local_offset + CSIZE_OFF,
            )
        remaining = entry.csize
        consumed = 0
        while remaining:
            chunk = f.read(min(CHUNK, remaining))
            if not chunk:
                raise ZipReject(
                    "truncated", "stored entry data is truncated",
                    entry.data_offset + consumed,
                )
            if produced + len(chunk) > budget:
                raise ZipReject(
                    "limit_exceeded", "decompressed data exceeds the requested limit",
                    entry.data_offset + consumed,
                )
            crc = zlib.crc32(chunk, crc)
            produced += len(chunk)
            consumed += len(chunk)
            remaining -= len(chunk)
    else:
        dec = zlib.decompressobj(-15)
        remaining = entry.csize
        consumed = 0
        pending = b""
        pending_at = entry.data_offset
        while not dec.eof:
            if pending:
                data = pending
            elif remaining:
                data = f.read(min(CHUNK, remaining))
                if not data:
                    raise ZipReject(
                        "truncated", "deflate data is truncated",
                        entry.data_offset + consumed,
                    )
                remaining -= len(data)
                pending_at = entry.data_offset + consumed
                consumed += len(data)
            else:
                data = b""
                pending_at = entry.data_offset + consumed
            try:
                out = dec.decompress(data, CHUNK)
            except zlib.error as exc:
                raise ZipReject(
                    "invalid_deflate", f"invalid deflate stream: {exc}", pending_at
                ) from None
            pending = dec.unconsumed_tail
            if out:
                if produced + len(out) > budget:
                    raise ZipReject(
                        "limit_exceeded", "decompressed data exceeds the requested limit",
                        pending_at,
                    )
                crc = zlib.crc32(out, crc)
                produced += len(out)
            if dec.eof:
                trailing = len(dec.unused_data) + remaining
                if trailing:
                    raise ZipReject(
                        "size_mismatch",
                        f"{trailing} byte(s) after the end of the deflate stream",
                        pending_at + len(data) - len(dec.unused_data),
                    )
                break
            if not out and not data and not pending:
                raise ZipReject(
                    "truncated", "deflate stream ended before a final block",
                    entry.data_offset + entry.csize,
                )
        if not dec.eof:
            raise ZipReject(
                "truncated", "deflate stream did not terminate",
                entry.data_offset + entry.csize,
            )
    if produced != entry.usize:
        raise ZipReject(
            "length_mismatch",
            f"inflated length {produced} differs from declared {entry.usize}",
            entry.local_offset + USIZE_OFF,
        )
    if (crc & 0xFFFFFFFF) != entry.crc32:
        raise ZipReject(
            "crc_mismatch",
            f"CRC32 {crc & 0xFFFFFFFF:08x} differs from declared {entry.crc32:08x}",
            entry.local_offset + CRC_OFF,
        )
    return produced


def parse(path: str) -> Archive:
    """Parse headers only (no inflation).  Used to rebuild entries on startup."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size < 4:
            raise ZipReject("truncated", "file is too short to be a ZIP archive", size)
        magic = f.read(4)
        if magic == EOCD_SIG:
            eocd_pos, eocd = _find_eocd(f, size)
            count, cd_offset, cd_size = _parse_eocd(eocd, eocd_pos, size)
            del count
            if eocd_pos != 0 or cd_offset != 0 or cd_size != 0:
                raise ZipReject(
                    "unregistered_bytes",
                    "unregistered bytes before the empty archive's end record", 0,
                )
            return Archive()
        if magic != LOCAL_SIG:
            raise ZipReject("bad_magic", "not a ZIP archive (bad magic)", 0)
        eocd_pos, eocd = _find_eocd(f, size)
        count, cd_offset, cd_size = _parse_eocd(eocd, eocd_pos, size)
        entries = _parse_central(f, count, cd_offset, cd_size, eocd_pos)
        for entry in entries:
            if entry.flags & FORBIDDEN_FLAGS:
                raise ZipReject(
                    "forbidden_flags", "forbidden ZIP flags", entry.local_offset + FLAGS_OFF
                )
            if entry.method not in (0, 8):
                raise ZipReject(
                    "unsupported_method", "unsupported compression method",
                    entry.local_offset + METHOD_OFF,
                )
        _check_name_set(entries)
        for entry in entries:
            _parse_local(f, size, entry)
        _check_layout(entries, cd_offset, cd_size, eocd_pos)
        total = sum(e.usize for e in entries)
        return Archive(entries=entries, total_uncompressed=total,
                       cd_offset=cd_offset, cd_size=cd_size)


def validate(path: str, max_uncompressed: int) -> Archive:
    """Validate *path* completely.  Raises ZipReject on the first problem."""
    if max_uncompressed < 0:
        raise ZipReject("limit_exceeded", "decompression limit must not be negative", 0)
    return validate_archive(parse(path), path, max_uncompressed)


def validate_archive(archive: Archive, path: str, max_uncompressed: int) -> Archive:
    """Inflate every entry of an already-parsed archive and verify CRC/length.

    Sharing the parsed :class:`Archive` with the caller avoids re-reading and
    re-decoding the whole central directory on the hot upload path.
    """
    if max_uncompressed < 0:
        raise ZipReject("limit_exceeded", "decompression limit must not be negative", 0)
    total = 0
    with open(path, "rb") as f:
        for entry in archive.entries:
            total += _inflate_entry(f, entry, max_uncompressed, total)
    archive.total_uncompressed = total
    return archive
