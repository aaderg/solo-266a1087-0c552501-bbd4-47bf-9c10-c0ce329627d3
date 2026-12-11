#!/usr/bin/env python3
"""Crash the service at random points while uploading; verify confirmed-only state.

For each iteration a fresh volume is started, two packages are mounted, then a
third upload is interrupted by SIGKILL at a random moment.  After restart the
mounts must be either the pre-upload set or the post-upload set (never a mix),
the publish counter must not go backwards, and every mount must still serve.
"""
import os, random, signal, shutil, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_service as t

def run(seed):
    random.seed(seed)
    vol = tempfile.mkdtemp(prefix="restart-race-")
    svc = t.Service(vol)
    svc.start()
    try:
        assert svc.upload("a", "a1", t.sample("manual-small.zip"))[0] == 201
        assert svc.upload("b", "b1", t.sample("manual-compressed.zip"))[0] == 201
        big = os.path.join(vol, "big.zip")
        t.make_big_stored(big, 24 * 1024 * 1024)
        gen_before = svc.status()["generation"]
        stop = threading.Event()
        def killer():
            time.sleep(random.uniform(0.0, 0.35))
            if svc.proc:
                svc.proc.send_signal(signal.SIGKILL)
            stop.set()
        th = threading.Thread(target=killer); th.start()
        try:
            svc.upload("c", "c1", big)
        except Exception:
            pass
        th.join()
        try:
            svc.proc.wait(timeout=5)
        except Exception:
            pass
        svc.proc = None
        svc.start()
        st = svc.status()
        names = sorted(m["name"] for m in st["mounts"])
        assert names in (["a", "b"], ["a", "b", "c"]), names
        assert st["generation"] >= gen_before, (gen_before, st["generation"])
        assert st["generation"] <= gen_before + 1
        for m in st["mounts"]:
            st2, _, body = svc.request("GET", "/mnt/%s/files" % m["name"])
            assert st2 == 200, (m, st2)
        # No temporary uploads survive.
        tmp = os.listdir(os.path.join(vol, "tmp"))
        assert tmp == [], tmp
        return names, st["generation"]
    finally:
        svc.stop()
        shutil.rmtree(vol, ignore_errors=True)

if __name__ == "__main__":
    outcomes = [run(s) for s in range(20)]
    print("20 crash/restart iterations ok:", sorted(set(map(str, outcomes))))
