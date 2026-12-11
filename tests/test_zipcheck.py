"""Unit tests for the ZIP validator itself (no HTTP involved)."""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import zipcheck  # noqa: E402


def write_temp(test: unittest.TestCase, blob: bytes) -> str:
    fd, path = tempfile.mkstemp(suffix=".zip")
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    test.addCleanup(os.unlink, path)
    return path


def good_zip(entries) -> bytes:
    """entries: list of (name, data, method).  Returns a valid archive."""
    import make_samples

    b = make_samples.Builder()
    for item in entries:
        name, data = item[0], item[1]
        method = item[2] if len(item) > 2 else 8
        b.entry(name, data, method=method, compress=method == 8)
    return b.finish()


class TestValidator(unittest.TestCase):
    def test_empty_archive(self):
        blob = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0, 0, 0, 0, 0)
        archive = zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(archive.entries, [])

    def test_eocd_comment_and_embedded_signature(self):
        # A stored entry whose payload contains "PK\x05\x06" must not confuse
        # the end-record scan.
        payload = b"xxPK\x05\x06" + b"\x00" * 18
        archive = zipcheck.validate(
            write_temp(self, good_zip([("a.bin", payload, 0)])), 1 << 20)
        self.assertEqual(archive.entries[0].usize, len(payload))

    def test_good_mixed(self):
        blob = good_zip([
            ("a.txt", "hello".encode(), 8),
            ("b/c.txt", "世界".encode(), 8),
            ("raw.bin", bytes(range(256)), 0),
            ("dir/", b"", 0),
        ])
        archive = zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual([e.name for e in archive.entries],
                         ["a.txt", "b/c.txt", "raw.bin", "dir"])
        self.assertEqual(archive.total_uncompressed, 5 + 6 + 256)

    def test_absolute_path(self):
        blob = good_zip([("/etc/passwd", b"x", 8)])
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(ctx.exception.code, "path_traversal")

    def test_dotdot_component(self):
        blob = good_zip([("safe/../../x", b"x", 8)])
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(ctx.exception.code, "path_traversal")

    def test_backslash(self):
        blob = good_zip([("a\\b", b"x", 8)])
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(ctx.exception.code, "path_traversal")

    def test_file_under_file(self):
        blob = good_zip([("a", b"x", 8), ("a/b", b"y", 8)])
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(ctx.exception.code, "duplicate_name")

    def test_trailing_garbage(self):
        blob = good_zip([("a.txt", b"hello", 8)]) + b"garbage"
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(ctx.exception.code, "unregistered_bytes")

    def test_off_by_one_limit(self):
        blob = good_zip([("a.txt", b"0123456789", 8)])
        path = write_temp(self, blob)
        zipcheck.validate(path, 10)
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(path, 9)
        self.assertEqual(ctx.exception.code, "limit_exceeded")

    def test_cumulative_limit(self):
        blob = good_zip([("a", b"12345", 8), ("b", b"67890", 8)])
        path = write_temp(self, blob)
        zipcheck.validate(path, 10)
        with self.assertRaises(zipcheck.ZipReject):
            zipcheck.validate(path, 9)

    def test_crc_and_offset_reported(self):
        path = os.path.join(ROOT, "samples", "bad-crc.zip")
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(path, 1 << 20)
        exc = ctx.exception
        self.assertEqual(exc.code, "crc_mismatch")
        self.assertEqual(exc.offset, 14)

    def test_declared_size_lie_detected(self):
        # Declared uncompressed size is smaller than reality: the deflate
        # stream itself reveals the truth.
        import make_samples

        b = make_samples.Builder()
        data = b"A" * 1000
        b.entry("x", data, method=8, usize=10)
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, b.finish()), 1 << 20)
        self.assertIn(ctx.exception.code, ("length_mismatch", "limit_exceeded"))

    def _patched_name(self, old: bytes, new: bytes) -> str:
        import make_samples

        self.assertEqual(len(old), len(new))
        b = make_samples.Builder()
        b.entry(old.decode("ascii"), b"ok", method=8)
        blob = b.finish()
        return write_temp(self, blob.replace(old, new))

    def test_non_utf8_name_without_flag(self):
        import make_samples

        b = make_samples.Builder()
        b.entry("plain.txt", b"ok", method=8, flags=0)
        blob = b.finish().replace(b"plain.txt", b"plai\xff.txt")
        # Bytes are valid cp437 when the UTF-8 flag is clear, so the archive
        # is accepted and the name is decoded as cp437.
        archive = zipcheck.validate(write_temp(self, blob), 1 << 20)
        self.assertEqual(archive.entries[0].name, "plai .txt")  # cp437 0xFF

    def test_utf8_flag_invalid_bytes(self):
        path = self._patched_name(b"plain.txt", b"plai\xff.txt")
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(path, 1 << 20)
        self.assertEqual(ctx.exception.code, "invalid_name")

    def test_store_declared_smaller_than_payload(self):
        import make_samples

        b = make_samples.Builder()
        b.entry("x", b"hello world", method=0, usize=5, compress=False)
        with self.assertRaises(zipcheck.ZipReject) as ctx:
            zipcheck.validate(write_temp(self, b.finish()), 1 << 20)
        self.assertEqual(ctx.exception.code, "size_mismatch")


if __name__ == "__main__":
    unittest.main(verbosity=2)
