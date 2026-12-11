#!/usr/bin/env python3
"""Focused checks for the v2 semantics added on top of the baseline."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_service as t  # noqa: E402

SAMPLES = t.SAMPLES


def jget(svc, path):
    return svc.json("GET", path)


def main() -> int:
    volume = tempfile.mkdtemp(prefix="mountvol-v2-")
    scratch = tempfile.mkdtemp(prefix="mountvol-scratch-")
    svc = t.Service(volume)
    svc.start()
    try:
        small = os.path.join(SAMPLES, "manual-small.zip")
        comp = os.path.join(SAMPLES, "manual-compressed.zip")

        # 1. Mount, then unmount, then replay the SAME request id/params.
        st, _, p = svc.upload("m", "req-A", small)
        assert st == 201, p
        v1 = p["data"]["version"]
        original_files = [f["name"] for f in p["data"]["files"]]
        assert svc.json("DELETE", "/mnt/m")[0] == 200
        # Wait for drain/GC: blob should be gone, sidecar retained.
        time.sleep(0.3)
        pkg = p["data"]["package_id"]
        assert not os.path.exists(os.path.join(volume, "packages", pkg + ".zip")), \
            "blob should be reclaimed after unmount"
        assert os.path.exists(os.path.join(volume, "packages", pkg + ".idx")), \
            "sidecar must survive to back replay listings"

        st, _, p2 = svc.upload("m", "req-A", small)
        assert st == 200 and p2["data"]["replayed"], p2
        assert p2["data"]["version"] == v1, "replay must return original publish number"
        replayed_files = [f["name"] for f in p2["data"]["files"]]
        assert replayed_files == original_files, \
            "replay must return the ORIGINAL full listing after unmount/GC"
        print("OK replay-after-unmount: version", v1, "files", replayed_files)

        # 2. Same request id, different limit -> 409 (even with same bytes).
        st, _, p3 = svc.upload("m", "req-A", small, limit=1024)
        assert st == 409 and p3["error"]["code"] == "request_conflict", p3
        print("OK changed-limit -> 409")

        # 3. Same request id, different bytes -> 409.
        st, _, p4 = svc.upload("m", "req-A", comp)
        assert st == 409, p4
        print("OK changed-bytes -> 409")

        # 4. Replay again stays idempotent and does not consume a number.
        gen_before = svc.status()["generation"]
        st, _, p5 = svc.upload("m", "req-A", small)
        assert st == 200 and p5["data"]["version"] == v1
        assert svc.status()["generation"] == gen_before
        print("OK replay idempotent, generation unchanged at", gen_before)

        # 5. Stored package that exceeds THIS request's limit is rejected even
        #    though the identical blob is already mounted under a bigger limit.
        big = os.path.join(scratch, "big.zip")
        t.make_big_stored(big, 4 * 1024 * 1024)
        st, _, p6 = svc.upload("big", "req-B", big, limit=64 << 20)
        assert st == 201, p6
        st, _, p7 = svc.upload("big2", "req-C", big, limit=1024)
        assert st == 422 and p7["error"]["code"] == "limit_exceeded", p7
        print("OK existing blob over smaller per-request limit -> 422")

        # 6. /api/mounts stays light (no files key), expand restores it.
        st, _, light = jget(svc, "/api/mounts")
        assert st == 200 and all("files" not in m for m in light["data"]), light
        st, _, full = jget(svc, "/api/mounts?expand=files")
        assert st == 200 and all("files" in m for m in full["data"])
        print("OK /api/mounts light by default, expand=files legacy payload")

        # 7. Volume bound: sidecars are tiny; volume <= unique blobs*1.15+1MiB
        #    after everything drains.
        svc.json("DELETE", "/mnt/m")
        svc.json("DELETE", "/mnt/big")
        time.sleep(0.4)
        st_body = svc.status()
        unique = st_body["unique_bytes"]
        volb = st_body["volume_bytes"]
        bound = unique * 1.15 + (1 << 20)
        assert volb <= bound, (volb, bound)
        print("OK volume bound: volume=%d unique=%d bound=%d" % (volb, unique, bound))
        print("ALL V2 SEMANTIC CHECKS PASSED")
        return 0
    finally:
        svc.stop()
        shutil.rmtree(volume, ignore_errors=True)
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
