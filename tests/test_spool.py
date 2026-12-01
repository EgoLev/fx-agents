"""Output spool: file-backed ring with absolute payload offsets."""
import multiprocessing
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents.spool import Spool


def _child_reader(path, count, queue):
    sp = Spool(Path(path))
    off, buf, torn = 0, b"", 0
    while True:
        r = sp.read(off, 4096)
        off = r["offset"]
        buf += r["data"]
        if r["total"] >= count * 9 and off >= r["total"]:
            break
    for line in buf.split(b"\n")[:-1]:
        body = line.split(b"] ", 1)[-1] if line.startswith(b"[") else line
        if len(body) != 8 or not body.startswith(b"rec"):
            torn += 1
    sp.close()
    queue.put((torn, buf.count(b"\n")))


class SpoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "t.spool"

    def mk(self, **kw):
        sp = Spool(self.path, **kw)
        self.addCleanup(sp.close)
        return sp

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_from_offset(self):
        sp = self.mk()
        sp.write("out", b"hello ")
        sp.write("err", b"world")
        r = sp.read(0)
        self.assertEqual(r["data"], b"[out] hello [err] world")
        self.assertEqual((r["offset"], r["total"], r["truncated"]), (11, 11, False))
        sp.write("out", b"!")
        r2 = sp.read(r["offset"])
        self.assertEqual((r2["data"], r2["offset"], r2["total"]), (b"[out] !", 12, 12))
        mid = sp.read(3)  # resumes inside a record: no prefix
        self.assertEqual(mid["data"], b"lo [err] world[out] !")
        lim = sp.read(0, 8)  # limit counts payload bytes
        self.assertEqual((lim["data"], lim["offset"]), (b"[out] hello [err] wo", 8))
        self.assertEqual(sp.read(lim["offset"])["data"], b"rld[out] !")
        self.assertEqual(sp.read(99)["data"], b"")

    def test_ring_keeps_newest_cap_bytes(self):
        sp = self.mk(cap=1024 * 1024)
        mib = 1024 * 1024
        for i in range(3):
            sp.write("out", bytes([65 + i]) * mib)
        r = sp.read(0, 2 * mib)
        self.assertEqual(r["total"], 3 * mib)
        self.assertTrue(r["truncated"])
        self.assertTrue(r["data"].replace(b"[out] ", b"", 1).startswith(b"C"))
        off, got = 2 * mib, b""
        while off < 3 * mib:
            nxt = sp.read(off)
            off = nxt["offset"]
            got += nxt["data"]
        self.assertEqual(got.replace(b"[out] ", b""), b"C" * mib)
        self.assertEqual(r["offset"], 2 * mib + 65536)
        self.assertFalse(sp.read(2 * mib)["truncated"])
        self.assertTrue(sp.read(2 * mib - 1)["truncated"])

    def test_binary_output_offsets(self):
        sp = self.mk()
        raw = b"\xff\xfe\x00\x80abc\x00"
        sp.write("out", raw)
        r = sp.read(0)
        self.assertEqual(r["data"], b"[out] " + raw)
        self.assertEqual((r["offset"], r["total"]), (len(raw), len(raw)))
        self.assertEqual(sp.read(2)["data"], raw[2:])

    def test_concurrent_writer_reader(self):
        sp = self.mk(cap=1024 * 1024)
        n = 10000

        def writer():
            for i in range(n):
                sp.write("out", b"rec%05d\n" % i)

        t = threading.Thread(target=writer)
        t.start()
        rd = self.mk()
        off, buf = 0, b""
        while True:
            r = rd.read(off, 1000)
            if r["offset"] == off:
                time.sleep(0.005)
            off = r["offset"]
            buf += r["data"]
            if off >= n * 9:
                break
        t.join()
        rd.close()
        sp.close()
        lines = buf.split(b"\n")[:-1]
        self.assertEqual(len(lines), n)
        for i, line in enumerate(lines):
            self.assertEqual(line.removeprefix(b"[out] "), b"rec%05d" % i)

    def test_cross_process_reader(self):
        sp = self.mk()
        n = 3000
        q = multiprocessing.Queue()
        p = multiprocessing.Process(target=_child_reader, args=(str(self.path), n, q))
        p.start()
        for i in range(n):
            sp.write("out", b"rec%05d\n" % i)
        torn, lines = q.get(timeout=60)
        p.join(30)
        self.assertEqual((torn, lines), (0, n))

    def test_crash_during_compaction_recovers(self):
        import os as _os
        from unittest import mock
        sp = self.mk(cap=1000)
        for i in range(40):
            sp.write("out", b"%03d" % i * 10)
        real = _os.replace
        with mock.patch("framex_agents.spool.os.replace", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                for i in range(40, 200):
                    sp.write("out", b"%03d" % i * 10)
        fresh = self.mk(cap=1000)
        r = fresh.read(0, 65536)
        self.assertTrue(r["total"] > 0)
        tail = fresh.read(r["total"] - 30)["data"]
        self.assertEqual(len(tail.replace(b"[out] ", b"")), 30)
        fresh.write("out", b"after")
        self.assertTrue(fresh.read(fresh.read(0)["total"] - 5)["data"].endswith(b"after"))
        for i in range(300):
            fresh.write("out", b"x" * 50)
        self.assertEqual(_os.path.getsize(self.path) <= 4000, True)

    def test_file_bounded_many_small_records(self):
        cap = 1024 * 1024
        sp = self.mk(cap=cap)
        worst = 0
        for i in range(1, 2000001):
            sp.write("o", b"x")
            if i % 100000 == 0:
                worst = max(worst, self.path.stat().st_size)
        self.assertLessEqual(worst, 3 * cap + cap)
        self.assertEqual(sp.read(0)["total"], 2000000)

    def test_file_bounded_huge_write(self):
        cap = 1024 * 1024
        sp = self.mk(cap=cap)
        sp.write("out", b"z" * (5 * cap))
        self.assertLessEqual(self.path.stat().st_size, 4 * cap)
        r = sp.read(0)
        self.assertEqual((r["total"], r["truncated"]), (5 * cap, True))

    def test_limit_clamped_and_corrupt_header(self):
        sp = self.mk()
        sp.write("out", b"a" * 100000)
        r = sp.read(0, 10**9)
        self.assertEqual(r["offset"], 65536)
        self.path.write_bytes(b"junk")
        with self.assertRaises(ValueError) as cm:
            sp.read(0)
        self.assertIn("corrupt spool header", str(cm.exception))

    def test_close_and_remove(self):
        sp = self.mk()
        sp.write("out", b"x")
        sp.close()
        sp.remove()
        self.assertFalse(self.path.exists())
        sp.remove()

    def test_reader_never_recreates_a_removed_spool(self):
        with self.assertRaises(FileNotFoundError):
            Spool(self.path, create=False)
        self.assertEqual(list(self.path.parent.iterdir()), [], "nothing is created")
        sp = self.mk()
        sp.write("out", b"kept")
        reader = Spool(self.path, create=False)
        self.assertEqual(reader.read(0)["data"], b"[out] kept")
        reader.close()
        sp.remove()
        with self.assertRaises(FileNotFoundError):
            Spool(self.path, create=False)
        self.assertEqual(list(self.path.parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
