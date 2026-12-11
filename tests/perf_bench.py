#!/usr/bin/env python3
"""Performance benchmark for the read-through mount service.

Scenario (from the service requirements):

* 8 mutually distinct .zip packages, each holding 40,000 small Deflate files
* mounted at 12 mount points (4 packages are mounted twice)
* one complete /files listing per mount point
* 10 GET /api/mounts calls
* 600 Range reads against the *last* files of the archives

Reports total wall time for the whole workload and the service peak RSS
(VmHWM).  The same harness can target the baseline implementation (set
APP_DIR to the baseline tree) so the <= 1/4 time and RSS claim can be
demonstrated directly.

Run:  python3 -I tests/perf_bench.py [--app-dir DIR] [--keep]
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

PKG_COUNT = 8
FILES_PER_PKG = 40_000
MOUNT_POINTS = 12          # 8 distinct + 4 duplicated
DUPLICATE_PKGS = 4
API_MOUNT_CALLS = 10
RANGE_READS = 600


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_package(path: str, seed: int, count: int) -> int:
    """Write a distinct valid 32-bit ZIP with *count* small Deflate entries.

    Streaming, fixed memory.  Returns the uncompressed total size.
    """
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    payload = ("entry-%d-body-" % seed).encode() + bytes((seed * 7 + 3) & 0xFF for _ in range(24))
    deflated = co.compress(payload) + co.flush()
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    usize, csize = len(payload), len(deflated)

    central = bytearray()
    total_uncompressed = 0
    with open(path, "wb") as f:
        for i in range(count):
            name = ("pkg%02d/dir%03d/file%05d.txt" % (seed, i % 256, i)).encode()
            local = struct.pack(
                "<4sHHHHHIIIHH", b"PK\x03\x04", 20, 0x0800, 8,
                0x6000, 0x5421, crc, csize, usize, len(name), 0,
            )
            f.write(local)
            f.write(name)
            f.write(deflated)
            offset = f.tell() - len(local) - len(name) - csize
            central += struct.pack(
                "<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, 0x0800, 8,
                0x6000, 0x5421, crc, csize, usize, len(name), 0, 0, 0, 0,
                0, offset,
            ) + name
            total_uncompressed += usize
        cd_off = f.tell()
        f.write(central)
        cd_size = len(central)
        f.write(struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, count, count,
            cd_size, cd_off, 0,
        ))
    return total_uncompressed


class Client:
    def __init__(self, port: int):
        self.port = port

    def request(self, method, path, body=None, headers=None, timeout=120):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def json(self, method, path, body=None, headers=None, timeout=120):
        st, hdr, data = self.request(method, path, body, headers, timeout)
        return st, hdr, json.loads(data.decode("utf-8"))

    def upload(self, name, rid, blob):
        return self.json("POST", "/mnt/%s" % name, body=blob, headers={
            "Content-Type": "application/zip",
            "Content-Length": str(len(blob)),
            "X-Request-Id": rid,
            "X-Max-Uncompressed": str(2 * 1024 * 1024 * 1024),
        })


def rss_peak_kb(pid: int) -> int:
    with open("/proc/%d/status" % pid) as f:
        for line in f:
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-dir", default=os.path.join(ROOT, "app"))
    ap.add_argument("--keep", action="store_true", help="leave the volume in place")
    args = ap.parse_args()

    work = tempfile.mkdtemp(prefix="perf-work-")
    volume = tempfile.mkdtemp(prefix="perf-vol-")
    port = free_port()
    env = dict(os.environ)
    env.update({
        "VOLUME_ROOT": volume, "HOST": "127.0.0.1", "PORT": str(port),
        "MAX_UPLOAD_BYTES": str(512 * 1024 * 1024),
        "PYTHONUNBUFFERED": "1",
    })
    proc = subprocess.Popen(
        [PY, "-I", os.path.join(args.app_dir, "server.py")],
        cwd="/", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    client = Client(port)
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), 0.2):
                    break
            except OSError:
                time.sleep(0.05)

        # ---- build the 8 distinct packages -------------------------------
        blobs = []
        t0 = time.time()
        for seed in range(PKG_COUNT):
            p = os.path.join(work, "pkg%02d.zip" % seed)
            total = build_package(p, seed, FILES_PER_PKG)
            blobs.append((p, open(p, "rb").read(), total))
        build_s = time.time() - t0

        # ---- mount at 12 points (4 duplicated) ---------------------------
        mount_plan: list[tuple[str, int]] = []
        for seed in range(PKG_COUNT):
            mount_plan.append(("m%02d-a" % seed, seed))
        for seed in range(DUPLICATE_PKGS):
            mount_plan.append(("m%02d-b" % seed, seed))
        assert len(mount_plan) == MOUNT_POINTS

        t0 = time.time()
        versions = []
        for idx, (name, seed) in enumerate(mount_plan):
            _path, blob, _total = blobs[seed]
            st, _h, payload = client.upload(name, "req-%03d" % idx, blob)
            assert st in (200, 201), payload
            versions.append(payload["data"]["version"])
        mount_s = time.time() - t0

        # ---- one full /files per mount point -----------------------------
        t0 = time.time()
        last_names = []
        for name, _seed in mount_plan:
            st, _h, data = client.request("GET", "/mnt/%s/files" % name)
            assert st == 200
            payload = json.loads(data)
            files = payload["data"]["files"]
            assert len(files) == FILES_PER_PKG, len(files)
            last_names.append(files[-1]["name"])
        files_s = time.time() - t0

        # ---- 10 x /api/mounts --------------------------------------------
        t0 = time.time()
        for _ in range(API_MOUNT_CALLS):
            st, _h, payload = client.json("GET", "/api/mounts")
            assert st == 200 and len(payload["data"]) == MOUNT_POINTS
        mounts_s = time.time() - t0

        # ---- 600 tail Range reads ----------------------------------------
        t0 = time.time()
        per = RANGE_READS // MOUNT_POINTS
        done = 0
        for (name, _seed), last_name in zip(mount_plan, last_names):
            enc = "/".join(__import__("urllib.parse", fromlist=["quote"]).quote(c)
                           for c in last_name.split("/"))
            for _i in range(per):
                st, hdr, data = client.request(
                    "GET", "/mnt/%s/file/%s" % (name, enc),
                    headers={"Range": "bytes=-16"},
                )
                assert st == 206, (st, data[:64])
                assert hdr["Content-Range"].startswith("bytes ")
                assert len(data) == 16
                done += 1
        range_s = time.time() - t0
        assert done == RANGE_READS, done

        total_s = mount_s + files_s + mounts_s + range_s
        peak_kb = rss_peak_kb(proc.pid)
        st_body = client.json("GET", "/api/status")[2]["data"]

        print("=" * 68)
        print("packages: %d distinct x %d deflate files | mounts: %d"
              % (PKG_COUNT, FILES_PER_PKG, MOUNT_POINTS))
        print("-" * 68)
        print("package build (local, not timed) : %8.3f s" % build_s)
        print("mount all 12 points              : %8.3f s" % mount_s)
        print("full /files x 12                 : %8.3f s" % files_s)
        print("/api/mounts x %d                 : %8.3f s"
              % (API_MOUNT_CALLS, mounts_s))
        print("tail Range reads x %d           : %8.3f s" % (RANGE_READS, range_s))
        print("-" * 68)
        print("TOTAL workload wall time         : %8.3f s" % total_s)
        print("peak RSS (VmHWM)                 : %8.1f MiB" % (peak_kb / 1024))
        print("active_bytes=%d unique_bytes=%d volume_bytes=%d"
              % (st_body["active_bytes"], st_body["unique_bytes"],
                 st_body["volume_bytes"]))
        bound = st_body["unique_bytes"] * 1.15 + (1 << 20)
        print("disk bound 1.15*unique+1MiB      : %d (ok=%s)"
              % (bound, st_body["volume_bytes"] <= bound))
        print("=" * 68)
        result = {
            "total_s": total_s, "mount_s": mount_s, "files_s": files_s,
            "mounts_s": mounts_s, "range_s": range_s,
            "peak_mib": peak_kb / 1024,
            "volume_bytes": st_body["volume_bytes"],
            "unique_bytes": st_body["unique_bytes"],
        }
        with open(os.path.join(work, "result.json"), "w") as f:
            json.dump(result, f, indent=2)
        if args.keep:
            print("volume kept at:", volume)
            print("work kept at:", work)
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(volume, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
