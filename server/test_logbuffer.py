"""Run from server/:  python3 -m unittest test_logbuffer"""
import threading
import unittest
from runner import LogBuffer


class LogBufferTests(unittest.TestCase):
    def test_routing_and_sources(self):
        b = LogBuffer()
        b.append("[446.3000M] a"); b.append("[446.0000M] b"); b.append("[system] c"); b.append("[error] d")
        self.assertEqual(b.sources(), ["system", "446.0000M", "446.3000M"])
        self.assertEqual(b.snapshot("446.0000M"), ["[446.0000M] b"])
        self.assertEqual(b.snapshot("system"), ["[system] c", "[error] d"])
        self.assertEqual(b.snapshot("nope"), [])

    def test_noisy_channel_cannot_evict_others(self):
        b = LogBuffer()
        b.append("[446.0000M] quiet 1"); b.append("[446.2250M] quiet 2"); b.append("[system] sys")
        for i in range(5000):
            b.append(f"[446.0750M] noise {i}")
        snap = b.snapshot("all", 300)
        self.assertEqual(len(snap), 300)
        for must in ("[446.0000M] quiet 1", "[446.2250M] quiet 2", "[system] sys"):
            self.assertIn(must, snap)
        self.assertEqual(snap[-1], "[446.0750M] noise 4999")             # newest noise kept
        self.assertEqual(len(b.snapshot("446.0750M", 1000)), 500)        # per-source cap

    def test_chronological_order(self):
        b = LogBuffer()
        for i in range(30):
            b.append(f"[446.0000M] {i}" if i % 2 else f"[446.3000M] {i}")
        nums = [int(l.split("] ")[1]) for l in b.snapshot("all", 300)]
        self.assertEqual(nums, sorted(nums))

    def test_iter_len_compat(self):
        b = LogBuffer()
        b.append("x")
        self.assertEqual(list(b), ["x"]); self.assertEqual(len(b), 1)

    def test_thread_safety(self):
        b = LogBuffer()
        def w(n):
            for i in range(2000):
                b.append(f"[446.{n}000M] {i}")
        ts = [threading.Thread(target=w, args=(n,)) for n in range(4)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(len(b), 4 * 500)


if __name__ == "__main__":
    unittest.main()
