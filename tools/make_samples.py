#!/usr/bin/env python3
"""Generate sample packages for the mount service.

Writes plain ZIPs using only the interpreter's zlib so the exact byte layout
is under our control (the malformed samples must be reproducible):

  manual-small.zip          a few stored + deflate files (good)
  manual-compressed.zip     highly compressible handbook (good, deflate)
  bad-magic.zip             not a ZIP at all
  bad-flag-encrypted.zip    general-purpose bit 0 set (encrypted)
  bad-flag-descriptor.zip   general-purpose bit 3 set (data descriptor)
  bad-method.zip            compression method 12 (bzip2)
  bad-local-name.zip        local header name differs from central directory
  bad-local-size.zip        local header uncompressed size differs
  bad-local-crc.zip         local header CRC32 differs
  bad-local-method.zip      local header method differs
  bad-zip64.zip             ZIP64 marker in the central directory
  bad-overlap.zip           second local entry overlaps the first
  bad-gap.zip               unregistered bytes between entries
  bad-traversal.zip         entry named ../../etc/passwd
  bad-duplicate.zip         two entries with the same name
  bad-crc.zip               declared CRC32 does not match the data
  bad-length.zip            declared uncompressed size does not match
  bad-truncated.zip         data cut short
  bomb-deflate.zip          one highly compressible entry, huge declared size
  bomb-overlap.zip          central directory declares two entries pointing at
                            the same (bomb) local record
  bomb-many.zip             many entries sharing one local record

Run:  python3 make_samples.py [outdir]
"""

from __future__ import annotations

import os
import struct
import sys
import zlib

EOCD = b"PK\x05\x06"
CD = b"PK\x01\x02"
LOCAL = b"PK\x03\x04"


def dos_time(hour=12, minute=0, second=0):
    return (hour << 11) | (minute << 5) | (second // 2)


def dos_date(year=2026, month=1, day=1):
    return ((year - 1980) << 9) | (month << 5) | day


def raw_deflate(data: bytes, level: int = 9) -> bytes:
    c = zlib.compressobj(level, zlib.DEFLATED, -15)
    return c.compress(data) + c.flush()


class Builder:
    """Assemble a ZIP with arbitrary (sometimes intentionally wrong) fields."""

    def __init__(self):
        self.out = bytearray()
        self.central = bytearray()

    def entry(self, name, data=b"", method=8, *, flags=0x0800, crc=None,
              usize=None, csize=None, local_name=None, extra=b"",
              local_extra=b"", comment=b"", start=None, declared_start=None,
              payload=None, compress=True, local_usize=None, local_csize=None,
              local_crc=None):
        raw_name = name.encode("utf-8")
        if method == 8 and compress:
            payload = raw_deflate(data) if payload is None else payload
        elif payload is None:
            payload = data
        real_crc = zlib.crc32(data) & 0xFFFFFFFF
        crc = real_crc if crc is None else crc
        usize = len(data) if usize is None else usize
        csize = len(payload) if csize is None else csize
        offset = len(self.out) if start is None else start
        lname = raw_name if local_name is None else local_name
        l_usize = usize if local_usize is None else local_usize
        l_csize = csize if local_csize is None else local_csize
        l_crc = crc if local_crc is None else local_crc
        header = struct.pack(
            "<4sHHHHHIIIHH", LOCAL, 20, flags, method,
            dos_time(), dos_date(), l_crc, l_csize, l_usize,
            len(lname), len(local_extra),
        ) + lname + local_extra
        self.out += header + payload
        cd_offset = offset if declared_start is None else declared_start
        self.central += struct.pack(
            "<4sHHHHHHIIIHHHHHII", CD, 20, 20, flags, method,
            dos_time(), dos_date(), crc, csize, usize,
            len(raw_name), len(extra), len(comment), 0, 0, 0,
            cd_offset,
        ) + raw_name + extra + comment
        return offset

    def raw(self, blob: bytes):
        self.out += blob

    def finish(self, comment=b"", cd_override=None):
        cd_off = len(self.out)
        self.out += self.central
        cd_size = len(self.central)
        count = len(self.central) and sum(
            1 for _ in range(0)
        ) or 0
        # count central records by scanning their signature
        count = self.central.count(CD)
        eocd = struct.pack(
            "<4sHHHHIIH", EOCD, 0, 0, count, count, cd_size, cd_off, len(comment)
        )
        if cd_override:
            cd_off, cd_size, count = cd_override
            eocd = struct.pack(
                "<4sHHHHIIH", EOCD, 0, 0, count, count, cd_size, cd_off, len(comment)
            )
        return bytes(self.out + eocd + comment)


def write(outdir: str, name: str, blob: bytes) -> None:
    path = os.path.join(outdir, name)
    with open(path, "wb") as f:
        f.write(blob)
    print("%-24s %8d bytes" % (name, len(blob)))


def handbook_text() -> bytes:
    sections = []
    for i in range(1, 41):
        sections.append(
            "## 第 %d 章 维护与巡检\n\n"
            "本节描述 %d 号机柜的离线操作步骤。所有步骤均在断网环境执行，"
            "并在操作前后核对校验值。\n"
            "步骤 1：确认电源与接地。\n"
            "步骤 2：按顺序断开信号线并记录编号。\n"
            "步骤 3：更换模块后执行自检，等待指示灯稳定。\n"
            "步骤 4：填写维护记录并归档。\n\n" % (i, i)
        )
    return ("离线维护手册\n\n" + "".join(sections)).encode("utf-8")


def main(outdir: str) -> None:
    os.makedirs(outdir, exist_ok=True)

    # --- good samples -----------------------------------------------------
    b = Builder()
    b.entry("README.md", b"# Offline handbook\n\nMount and read.\n",
            method=8)
    b.entry("docs/intro.txt", "这是一个离线手册示例。\n".encode("utf-8"), method=8)
    b.entry("docs/raw.bin", bytes(range(256)) * 4, method=0, compress=False)
    b.entry("assets/", b"", method=0, compress=False)
    write(outdir, "manual-small.zip", b.finish())

    text = handbook_text()
    b = Builder()
    b.entry("handbook/main.md", text, method=8)
    b.entry("handbook/notes.txt", ("修订记录\n" * 500).encode("utf-8"), method=8)
    write(outdir, "manual-compressed.zip", b.finish())

    # --- malformed samples ------------------------------------------------
    write(outdir, "bad-magic.zip", b"NOTAZIP!" + b"\x00" * 128)

    b = Builder()
    b.entry("secret.txt", b"classified", method=8, flags=0x0801)
    write(outdir, "bad-flag-encrypted.zip", b.finish())

    b = Builder()
    b.entry("streamed.txt", b"hello", method=8, flags=0x0808)
    write(outdir, "bad-flag-descriptor.zip", b.finish())

    b = Builder()
    b.entry("bzip.txt", b"hello" * 10, method=12, compress=False)
    write(outdir, "bad-method.zip", b.finish())

    b = Builder()
    b.entry("doc.txt", b"local name mismatch", method=8,
            local_name=b"other.txt")
    write(outdir, "bad-local-name.zip", b.finish())

    b = Builder()
    data = b"only the local header lies about the size"
    b.entry("doc.txt", data, method=8, local_usize=len(data) + 7)
    write(outdir, "bad-local-size.zip", b.finish())

    b = Builder()
    b.entry("doc.txt", b"local crc differs", method=8, local_crc=0x12345678)
    write(outdir, "bad-local-crc.zip", b.finish())

    b = Builder()
    # Central directory says Deflate, local header says stored.
    b.entry("doc.txt", b"method mismatch", method=8, compress=True)
    blob = bytearray(b.finish())
    blob[8:10] = struct.pack("<H", 0)
    write(outdir, "bad-local-method.zip", bytes(blob))

    b = Builder()
    b.entry("doc.txt", b"declared size mismatch", method=8,
            usize=len(b"declared size mismatch") + 3)
    write(outdir, "bad-length.zip", b.finish())

    b = Builder()
    b.entry("zip64.txt", b"x" * 64, method=8, csize=0xFFFFFFFF)
    write(outdir, "bad-zip64.zip", b.finish())

    # Two entries, the second local record starts inside the first payload.
    b = Builder()
    b.entry("a.txt", b"A" * 64, method=8)
    overlap_at = b.out.index(b"PK\x03\x04") + 30 + 5 + 4
    second = struct.pack("<4sHHHHHIIIHH", LOCAL, 20, 0x0800, 8, dos_time(),
                         dos_date(), zlib.crc32(b"B") & 0xFFFFFFFF,
                         len(raw_deflate(b"B")), 1, 5, 0) + b"b.txt" + raw_deflate(b"B")
    b.out[overlap_at:overlap_at + len(second)] = second
    b.central += struct.pack(
        "<4sHHHHHHIIIHHHHHII", CD, 20, 20, 0x0800, 8, dos_time(), dos_date(),
        zlib.crc32(b"B") & 0xFFFFFFFF, len(raw_deflate(b"B")), 1,
        5, 0, 0, 0, 0, 0, overlap_at,
    ) + b"b.txt"
    write(outdir, "bad-overlap.zip", b.finish())

    b = Builder()
    b.entry("a.txt", b"alpha", method=8)
    b.raw(b"\x00" * 8)  # stray bytes between the entry and the central directory
    write(outdir, "bad-gap.zip", b.finish())

    b = Builder()
    b.entry("../../etc/passwd", b"root:x:0:0", method=8)
    write(outdir, "bad-traversal.zip", b.finish())

    b = Builder()
    b.entry("dup.txt", b"first", method=8)
    b.entry("dup.txt", b"second", method=8)
    write(outdir, "bad-duplicate.zip", b.finish())

    b = Builder()
    b.entry("crc.txt", b"crc mismatch payload", method=8, crc=0xDEADBEEF)
    write(outdir, "bad-crc.zip", b.finish())

    b = Builder()
    b.entry("cut.txt", b"this payload will be cut" * 10, method=8)
    blob = b.finish()
    write(outdir, "bad-truncated.zip", blob[: len(blob) // 2])

    # --- bombs ------------------------------------------------------------
    # 32 MiB of zeroes compresses to ~32 KiB: declared size is honest but the
    # decompression budget must stop it.
    zeros = b"\x00" * (32 * 1024 * 1024)
    b = Builder()
    b.entry("zeros.bin", zeros, method=8)
    write(outdir, "bomb-deflate.zip", b.finish())

    # Overlapping bomb: two central records both point at one huge record.
    payload = raw_deflate(zeros)
    crc = zlib.crc32(zeros) & 0xFFFFFFFF
    local = struct.pack("<4sHHHHHIIIHH", LOCAL, 20, 0x0800, 8, dos_time(),
                        dos_date(), crc, len(payload), len(zeros), 9, 0) + b"zeros.bin"
    b = Builder()
    b.raw(local + payload)
    for _ in range(2):
        b.central += struct.pack(
            "<4sHHHHHHIIIHHHHHII", CD, 20, 20, 0x0800, 8, dos_time(), dos_date(),
            crc, len(payload), len(zeros), 9, 0, 0, 0, 0, 0, 0,
        ) + b"zeros.bin"
    write(outdir, "bomb-overlap.zip", b.finish())

    # Many entries sharing one local record (amplification via entry count).
    b = Builder()
    first = struct.pack("<4sHHHHHIIIHH", LOCAL, 20, 0x0800, 8, dos_time(),
                        dos_date(), crc, len(payload), len(zeros), 9, 0) + b"zeros.bin"
    b.raw(first + payload)
    for i in range(64):
        nm = ("part-%02d.bin" % i).encode()
        b.central += struct.pack(
            "<4sHHHHHHIIIHHHHHII", CD, 20, 20, 0x0800, 8, dos_time(), dos_date(),
            crc, len(payload), len(zeros), len(nm), 0, 0, 0, 0, 0, 0,
        ) + nm
    write(outdir, "bomb-many.zip", b.finish())


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "samples"))
