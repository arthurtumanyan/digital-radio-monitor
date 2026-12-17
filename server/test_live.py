"""Run from server/:  python3 -m unittest test_live"""
import array
import os
import struct
import tempfile
import time
import unittest

import live


def wav_header(channels=2, rate=8000, bits=16, extra_chunk=True):
    """Header as a writer leaves it before closing: RIFF and data sizes still 0."""
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
    head = b"RIFF" + struct.pack("<I", 0) + b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    if extra_chunk:
        head += b"LIST" + struct.pack("<I", 5) + b"INFOx" + b"\0"      # odd size: padded to even
    return head + b"data" + struct.pack("<I", 0)


def pcm(*samples):
    return array.array("h", samples).tobytes()


class DownmixTests(unittest.TestCase):
    def test_slots_are_summed_and_clamped(self):
        self.assertEqual(live.downmix(pcm(100, -40, 30000, 30000, -30000, -30000), 2), pcm(60, 32767, -32768))

    def test_mono_passes_through(self):
        self.assertEqual(live.downmix(pcm(1, 2, 3), 1), pcm(1, 2, 3))


class WavTailTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def path(self, name):
        return os.path.join(self.dir, name)

    def test_follows_a_growing_file(self):
        p = self.path("a.wav.tmp")
        with open(p, "wb") as fh:
            fh.write(b"RIFF")                       # header not complete yet
            fh.flush()
            tail = live.WavTail(p)
            self.assertEqual(tail.read(), b"")
            fh.write(wav_header()[4:] + pcm(1, 2, 3))   # one and a half stereo frames
            fh.flush()
            self.assertEqual(tail.read(), pcm(3))
            self.assertEqual((tail.channels, tail.rate), (2, 8000))
            fh.write(pcm(4, 10, 20))
            fh.flush()
            self.assertEqual(tail.read(), pcm(7, 30))
            self.assertEqual(tail.read(), b"")
        tail.close()

    def test_rejects_other_sample_formats(self):
        p = self.path("b.wav")
        with open(p, "wb") as fh:
            fh.write(wav_header(bits=8) + b"\0" * 8)
        tail = live.WavTail(p)
        with self.assertRaises(ValueError):
            tail.read()
        tail.close()


class VoiceStreamTests(unittest.TestCase):
    def test_follows_file_rotation_then_ends(self):
        d = tempfile.mkdtemp()
        first, second = os.path.join(d, "1.wav.tmp"), os.path.join(d, "2.wav.tmp")
        current = {"label": first}
        with open(first, "wb") as fh:
            fh.write(wav_header(channels=1))
        old_gone = live.VOICE_GONE_S
        live.VOICE_GONE_S = 0.5
        try:
            stream = live.VoiceStream("label", current.get)
            q = stream.out.subscribe()
            with open(first, "ab") as fh:           # written after subscribing, so no frame is published unseen
                fh.write(pcm(1, 2))
            self.assertEqual(q.get(timeout=2), pcm(1, 2))
            with open(first, "ab") as fh:
                fh.write(pcm(3))                    # last frames of the finished file
            with open(second, "wb") as fh:
                fh.write(wav_header(channels=1) + pcm(4, 5))
            current["label"] = second
            got = b""
            while len(got) < 6:
                got += q.get(timeout=2)
            self.assertEqual(got, pcm(3, 4, 5))
            current.pop("label")
            deadline = time.time() + 5
            while time.time() < deadline:
                if q.get(timeout=5) is None:
                    break
            self.assertTrue(stream.out.closed)
        finally:
            live.VOICE_GONE_S = old_gone


class BroadcastTests(unittest.TestCase):
    def test_close_reaches_full_queues_and_late_subscribers(self):
        b = live.Broadcast(queue_size=2)
        q = b.subscribe()
        for i in range(5):
            b.publish(bytes([i]))
        self.assertEqual(q.qsize(), 2)
        b.close()
        items = [q.get_nowait() for _ in range(q.qsize())]
        self.assertIsNone(items[-1])
        self.assertIsNone(b.subscribe().get_nowait())

    def test_idle_time_starts_when_last_listener_leaves(self):
        b = live.Broadcast()
        q = b.subscribe()
        time.sleep(0.05)
        before = time.time()
        b.unsubscribe(q)
        self.assertEqual(b.listeners(), 0)
        self.assertGreaterEqual(b.idle_since, before)


if __name__ == "__main__":
    unittest.main()
