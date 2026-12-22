"""Archive retention: plan and apply. Run from server/:  python3 -m unittest test_retention"""
import os
import shutil
import sys
import tempfile
import time
import unittest

import retention


class PlanTests(unittest.TestCase):
    def test_age_then_size(self):
        now = 1_000_000
        files = [("a", now - 10 * 86400, 100), ("b", now - 5 * 86400, 100), ("c", now - 86400, 100), ("d", now, 100)]
        self.assertEqual(retention.plan(files, now), [])
        self.assertEqual(retention.plan(files, now, max_days=7), ["a"])
        self.assertEqual(retention.plan(files, now, max_bytes=250), ["a", "b"])
        self.assertEqual(retention.plan(files, now, max_days=7, max_bytes=150), ["a", "b", "c"])
        self.assertEqual(retention.plan(files, now, max_days=30, max_bytes=1000), [])

    def test_delete_takes_sidecars_and_empty_day_folder(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        day = os.path.join(tmp, "2026-12-01"); os.makedirs(day)
        p = os.path.join(day, "x.mp3")
        for f in (p, p + ".call.json", p + ".transcript.json"):
            with open(f, "w") as fh:
                fh.write("12345")
        top = os.path.join(tmp, "staged.wav")
        open(top, "w").close()
        self.assertEqual(retention.delete(p, tmp), 15)
        self.assertFalse(os.path.exists(day))
        retention.delete(top, tmp)
        self.assertTrue(os.path.isdir(tmp))                        # never the archive folder itself


class ServerTests(unittest.TestCase):
    def test_apply(self):
        sys.modules.setdefault("pymongo", None)
        import server
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        saved = {k: server._settings.get(k) for k in ("archive_dir", "retention_days", "retention_max_gb")}
        self.addCleanup(lambda: server._settings.update(saved))
        server._settings.update(archive_dir=tmp, retention_days=0, retention_max_gb=0)
        paths = []
        for i, age in enumerate((40, 20, 1)):
            day = os.path.join(tmp, f"2026-11-{10 + i}"); os.makedirs(day)
            p = os.path.join(day, f"voice-446.0000M-dmr-8K-{i}-{i + 1}-9_77.mp3")
            with open(p, "wb") as f:
                f.write(b"x" * 1024 * 1024)
            with open(p + ".call.json", "w") as f:
                f.write("{}")
            t = time.time() - age * 86400
            os.utime(p, (t, t))
            paths.append(p)
        self.assertEqual(server.apply_retention(), 0)                # off
        server._settings.update(retention_days=30)
        self.assertEqual(server.apply_retention(), 1)
        self.assertEqual([os.path.exists(p) for p in paths], [False, True, True])
        server._settings.update(retention_days=0, retention_max_gb=1.5 / 1024)   # 1.5 MB
        self.assertEqual(server.apply_retention(), 1)
        self.assertEqual([os.path.exists(p) for p in paths], [False, False, True])
        self.assertFalse(os.path.exists(paths[1] + ".call.json"))


if __name__ == "__main__":
    unittest.main()
