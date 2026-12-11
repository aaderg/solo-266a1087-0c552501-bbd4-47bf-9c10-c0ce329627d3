#!/usr/bin/env python3
"""End-to-end tests for the mount service (stdlib only).

Starts the real server as a subprocess against a fresh volume, then exercises
upload, replay, conflict, hot swap, range reads, drains, crash restart and the
volume-size / memory bounds.

Run:  python3 -I tests/test_service.py
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
SAMPLES = os.path.join(ROOT, "samples")
PY = sys.executable

PASSED = []
FAILED = []


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Service:
    def __init__(self, volume: str, port: int | None = None):
        self.volume = volume
        self.port = port or free_port()
        self.proc = None

    def start(self) -> None:
        env = dict(os.environ)
        env.update({
            "VOLUME_ROOT": self.volume,
            "HOST": "127.0.0.1",
            "PORT": str(self.port),
            "MAX_UPLOAD_BYTES": str(256 * 1024 * 1024),
            "PYTHONUNBUFFERED": "1",
        })
        self.proc = subprocess.Popen(
            [PY, "-I", os.path.join(APP, "server.py")],
            cwd="/", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), 0.2):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("server did not start")

    def kill9(self) -> None:
        if self.proc:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait(timeout=10)
            self.proc = None

    def stop(self) -> None:
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None, timeout: float = 30):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def json(self, method: str, path: str, body=None, headers=None, timeout=120):
        status, hdrs, data = self.request(method, path, body, headers, timeout)
        try:
            payload = json.loads(data.decode("utf-8"))
        except ValueError:
            payload = None
        return status, hdrs, payload

    def upload(self, name: str, request_id: str, path: str,
               limit: int | None = None, body: bytes | None = None):
        if body is None:
            with open(path, "rb") as f:
                body = f.read()
        headers = {
            "Content-Type": "application/zip",
            "Content-Length": str(len(body)),
            "X-Request-Id": request_id,
        }
        if limit is not None:
            headers["X-Max-Uncompressed"] = str(limit)
        return self.json("POST", "/mnt/%s" % name, body=body, headers=headers)

    def status(self):
        return self.json("GET", "/api/status")[2]["data"]

    def rss_peak_kb(self) -> int:
        with open("/proc/%d/status" % self.proc.pid) as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
        return 0

    def rss_kb(self) -> int:
        with open("/proc/%d/status" % self.proc.pid) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        return 0


def sample(name: str) -> str:
    return os.path.join(SAMPLES, name)


def make_big_stored(path: str, size: int) -> None:
    """A valid archive holding one large stored entry, built with fixed memory."""
    import struct
    import zlib

    name = b"big.bin"
    crc = 0
    with open(path, "wb") as f:
        f.write(b"\x00" * 30)  # placeholder local header
        f.write(name)
        left = size
        chunk = bytes(range(256)) * 256
        while left:
            piece = chunk[: min(len(chunk), left)]
            f.write(piece)
            crc = zlib.crc32(piece, crc)
            left -= len(piece)
        local = struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, 0x0800, 0,
                            0, 0x21, crc & 0xFFFFFFFF, size, size,
                            len(name), 0) + name
        cd_off = 30 + len(name) + size
        f.seek(0)
        f.write(local)
        cd = struct.pack("<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, 0x0800, 0,
                         0, 0x21, crc & 0xFFFFFFFF, size, size, len(name),
                         0, 0, 0, 0, 0, 0) + name
        f.seek(cd_off)
        f.write(cd)
        f.write(struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1,
                            len(cd), cd_off, 0))


class Base(unittest.TestCase):
    volume = ""
    svc: Service

    @classmethod
    def setUpClass(cls):
        cls.volume = tempfile.mkdtemp(prefix="mountvol-test-")
        cls.svc = Service(cls.volume)
        cls.svc.start()

    @classmethod
    def tearDownClass(cls):
        cls.svc.stop()
        shutil.rmtree(cls.volume, ignore_errors=True)


class TestBasic(Base):
    def test_01_mount_and_listing(self):
        status, hdrs, payload = self.svc.upload(
            "manual", "req-1", sample("manual-small.zip"))
        self.assertEqual(status, 201, payload)
        data = payload["data"]
        self.assertEqual(data["version"], 1)
        self.assertFalse(data["replayed"])
        self.assertEqual([f["name"] for f in data["files"]],
                         ["README.md", "docs/intro.txt", "docs/raw.bin"])
        st = self.svc.status()
        mounts = {m["name"]: m for m in st["mounts"]}
        self.assertIn("manual", mounts)
        self.assertEqual(mounts["manual"]["version"], 1)
        self.assertGreater(st["active_bytes"], 0)
        self.assertGreaterEqual(st["volume_bytes"], st["active_bytes"])

    def test_02_web_ui(self):
        status, hdrs, body = self.svc.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"mount", body.lower())

    def test_03_download_and_range(self):
        status, hdrs, body = self.svc.request("GET", "/mnt/manual/file/README.md")
        self.assertEqual(status, 200)
        full = b"# Offline handbook\n\nMount and read.\n"
        self.assertEqual(body, full)
        status, hdrs, body = self.svc.request(
            "GET", "/mnt/manual/file/README.md", headers={"Range": "bytes=2-8"})
        self.assertEqual(status, 206)
        self.assertEqual(body, full[2:9])
        self.assertEqual(hdrs["Content-Range"], "bytes 2-8/%d" % len(full))
        status, hdrs, body = self.svc.request(
            "GET", "/mnt/manual/file/README.md", headers={"Range": "bytes=999-1000"})
        self.assertEqual(status, 416)
        self.assertEqual(hdrs["Content-Range"], "bytes */%d" % len(full))
        status, hdrs, body = self.svc.request(
            "GET", "/mnt/manual/file/docs/raw.bin", headers={"Range": "bytes=-16"})
        self.assertEqual(status, 206)
        self.assertEqual(len(body), 16)
        status, hdrs, body = self.svc.request("GET", "/mnt/manual/preview/docs/intro.txt")
        self.assertEqual(status, 200)
        self.assertIn("离线手册".encode("utf-8"), body)

    def test_04_replay_same_request(self):
        body = open(sample("manual-small.zip"), "rb").read()
        status, hdrs, payload = self.svc.upload(
            "manual", "req-1", sample("manual-small.zip"), body=body)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["version"], 1)
        self.assertTrue(payload["data"]["replayed"])
        self.assertEqual(self.svc.status()["generation"], 1)

    def test_05_replay_conflict(self):
        body = open(sample("manual-compressed.zip"), "rb").read()
        status, hdrs, payload = self.svc.upload(
            "manual", "req-1", sample("manual-small.zip"), body=body)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["error"]["code"], "request_conflict")
        self.assertEqual(self.svc.status()["mounts"][0]["version"], 1)

    def test_06_hot_swap(self):
        status, hdrs, payload = self.svc.upload(
            "manual", "req-2", sample("manual-compressed.zip"))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["version"], 2)
        status, hdrs, payload = self.svc.json("GET", "/mnt/manual/files")
        self.assertEqual(payload["data"]["version"], 2)
        names = {f["name"] for f in payload["data"]["files"]}
        self.assertIn("handbook/main.md", names)

    def test_07_new_mount_gets_next_number(self):
        status, hdrs, payload = self.svc.upload(
            "other", "req-3", sample("manual-small.zip"))
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["version"], 3)


class TestRejection(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.svc.upload("keep", "keep-1", sample("manual-small.zip"))

    def _reject(self, filename: str, code: str, limit: int | None = None):
        before = self.svc.status()
        status, hdrs, payload = self.svc.upload(
            "keep", "bad-" + filename, sample(filename), limit=limit)
        self.assertEqual(status, 422, (filename, payload))
        self.assertEqual(payload["error"]["code"], code,
                         (filename, payload))
        self.assertIn("offset", payload["error"])
        self.assertGreaterEqual(payload["error"]["offset"], 0)
        after = self.svc.status()
        self.assertEqual(before["generation"], after["generation"],
                         "rejected package consumed a publish number: " + filename)
        self.assertEqual(before["mounts"], after["mounts"])
        # The service is still alive and the original mount still downloads.
        status, _, body = self.svc.request("GET", "/mnt/keep/file/README.md")
        self.assertEqual(status, 200)
        self.assertIn(b"Offline handbook", body)

    def test_bad_magic(self):
        self._reject("bad-magic.zip", "bad_magic")

    def test_encrypted(self):
        self._reject("bad-flag-encrypted.zip", "forbidden_flags")

    def test_descriptor(self):
        self._reject("bad-flag-descriptor.zip", "forbidden_flags")

    def test_method(self):
        self._reject("bad-method.zip", "unsupported_method")

    def test_local_name(self):
        self._reject("bad-local-name.zip", "name_mismatch")

    def test_local_size(self):
        self._reject("bad-local-size.zip", "size_mismatch")

    def test_local_crc(self):
        self._reject("bad-local-crc.zip", "header_mismatch")

    def test_local_method(self):
        self._reject("bad-local-method.zip", "header_mismatch")

    def test_zip64(self):
        self._reject("bad-zip64.zip", "unsupported_zip64")

    def test_overlap(self):
        self._reject("bad-overlap.zip", "overlap")

    def test_gap(self):
        self._reject("bad-gap.zip", "unregistered_bytes")

    def test_traversal(self):
        self._reject("bad-traversal.zip", "path_traversal")

    def test_duplicate(self):
        self._reject("bad-duplicate.zip", "duplicate_name")

    def test_crc(self):
        self._reject("bad-crc.zip", "crc_mismatch")

    def test_length(self):
        self._reject("bad-length.zip", "length_mismatch")

    def test_truncated(self):
        self._reject("bad-truncated.zip", "eocd_missing")

    def test_deflate_bomb_limit(self):
        self._reject("bomb-deflate.zip", "limit_exceeded", limit=1024 * 1024)

    def test_overlap_bomb(self):
        status, hdrs, payload = self.svc.upload(
            "keep", "bomb-overlap", sample("bomb-overlap.zip"),
            limit=1024 * 1024)
        self.assertEqual(status, 422, payload)
        self.assertIn(payload["error"]["code"],
                      ("duplicate_name", "overlap", "name_mismatch"))

    def test_many_bomb(self):
        status, hdrs, payload = self.svc.upload(
            "keep", "bomb-many", sample("bomb-many.zip"), limit=1024 * 1024)
        self.assertEqual(status, 422, payload)

    def test_exact_limit_ok(self):
        # 32 MiB entry with an exact budget passes, one byte less fails.
        status, hdrs, payload = self.svc.upload(
            "bombs", "bomb-ok", sample("bomb-deflate.zip"),
            limit=32 * 1024 * 1024)
        self.assertEqual(status, 201, payload)
        status, hdrs, payload = self.svc.upload(
            "bombs2", "bomb-short", sample("bomb-deflate.zip"),
            limit=32 * 1024 * 1024 - 1)
        self.assertEqual(status, 422, payload)
        self.assertEqual(payload["error"]["code"], "limit_exceeded")
        self.svc.json("DELETE", "/mnt/bombs2")
        self.svc.json("DELETE", "/mnt/bombs")


class TestUnmountAndDrain(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.svc.upload("drain", "d1", sample("manual-small.zip"))
        cls.svc.upload("gone", "g1", sample("manual-small.zip"))

    def test_unmount(self):
        status, _, payload = self.svc.json("DELETE", "/mnt/gone")
        self.assertEqual(status, 200, payload)
        self.assertNotIn("gone", {m["name"] for m in self.svc.status()["mounts"]})
        status, _, _ = self.svc.request("GET", "/mnt/gone/file/README.md")
        self.assertEqual(status, 404)
        status, _, _ = self.svc.json("DELETE", "/mnt/gone")
        self.assertEqual(status, 404)

    def test_swap_and_drain(self):
        # Start a deliberately slow download of a large old version, swap the
        # mount, and verify the reader keeps the old bytes while the new
        # version is served to fresh requests.
        big_path = os.path.join(self.volume, "..", "big-%d.zip" % os.getpid())
        make_big_stored(big_path, 8 * 1024 * 1024)
        status, _, payload = self.svc.upload("slow", "s1", big_path, limit=64 << 20)
        self.assertEqual(status, 201, payload)
        v1 = payload["data"]["version"]

        conn = http.client.HTTPConnection("127.0.0.1", self.svc.port, timeout=30)
        conn.request("GET", "/mnt/slow/file/big.bin")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        first = resp.read(1024 * 1024)
        self.assertEqual(first, (bytes(range(256)) * 4096))

        status, _, payload = self.svc.upload("slow", "s2", sample("manual-compressed.zip"))
        self.assertEqual(status, 200, payload)
        v2 = payload["data"]["version"]
        self.assertGreater(v2, v1)

        # New request sees the new version.
        status, hdrs, body = self.svc.request("GET", "/mnt/slow/file/handbook/main.md")
        self.assertEqual(status, 200)
        self.assertEqual(int(hdrs["X-Package-Version"]), v2)

        # Old stream still completes, entirely from the old package.
        rest = resp.read()
        self.assertEqual(len(first) + len(rest), 8 * 1024 * 1024)
        self.assertEqual(rest[-4096:], (bytes(range(256)) * 16))
        conn.close()

        deadline = time.time() + 10
        while time.time() < deadline:
            st = self.svc.status()
            if st["volume_bytes"] <= st["active_bytes"] * 1.15 + (1 << 20):
                break
            time.sleep(0.1)
        st = self.svc.status()
        self.assertLessEqual(st["volume_bytes"], st["active_bytes"] * 1.15 + (1 << 20),
                             "volume did not drain after swap: %r" % st)
        os.unlink(big_path)


class TestRestart(Base):
    def test_crash_restart(self):
        self.svc.upload("persist", "p1", sample("manual-small.zip"))
        self.svc.upload("persist", "p2", sample("manual-compressed.zip"))
        before = self.svc.status()
        self.assertEqual(before["generation"], 2)
        self.svc.kill9()
        self.svc.start()
        after = self.svc.status()
        self.assertEqual(after["generation"], 2)
        self.assertEqual([m["name"] for m in after["mounts"]], ["persist"])
        self.assertEqual(after["mounts"][0]["version"], 2)
        status, _, body = self.svc.request("GET", "/mnt/persist/file/handbook/main.md")
        self.assertEqual(status, 200)
        self.assertIn("第 1 章".encode("utf-8"), body)
        # A fresh mount after restart keeps increasing.
        status, _, payload = self.svc.upload("after", "p3", sample("manual-small.zip"))
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["version"], 3)
        # The old request id still replays after restart.
        status, _, payload = self.svc.upload("persist", "p1", sample("manual-small.zip"))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["version"], 1)


class TestMemoryBound(unittest.TestCase):
    def test_peak_memory_constant(self):
        volume = tempfile.mkdtemp(prefix="mountvol-mem-")
        svc = Service(volume)
        svc.start()
        try:
            small = os.path.join(volume, "small.zip")
            with open(sample("manual-small.zip"), "rb") as src, open(small, "wb") as dst:
                dst.write(src.read())
            svc.upload("m", "r1", small)
            base = svc.rss_peak_kb()
            big = os.path.join(volume, "big.zip")
            make_big_stored(big, 96 * 1024 * 1024)
            status, _, payload = svc.upload("m", "r2", big, limit=128 << 20)
            self.assertEqual(status, 200, payload)
            peak = svc.rss_peak_kb()
            growth_mb = (peak - base) / 1024.0
            self.assertLess(growth_mb, 24,
                            "peak RSS grew by %.1f MiB for a 96 MiB package" % growth_mb)
            # Deflate bomb: 32 MiB of output from a 32 KiB package, limit just
            # above; memory must not track the decompressed volume.
            status, _, payload = svc.upload("b", "r3", sample("bomb-deflate.zip"),
                                            limit=32 * 1024 * 1024)
            self.assertEqual(status, 201, payload)
            peak2 = svc.rss_peak_kb()
            self.assertLess((peak2 - base) / 1024.0, 24,
                            "peak RSS grew during inflation")
            os.unlink(big)
        finally:
            svc.stop()
            shutil.rmtree(volume, ignore_errors=True)


def main() -> int:
    loader = unittest.TestLoader()
    loader.sortTestMethodsUsing = lambda a, b: (a > b) - (a < b)
    suite = unittest.TestSuite()
    for case in (TestBasic, TestRejection, TestUnmountAndDrain, TestRestart,
                 TestMemoryBound):
        suite.addTests(loader.loadTestsFromTestCase(case))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
