import array
import math
import threading
import time
import unittest
import wave

import live_stt
from live import Broadcast, VOICE_RATE
from live_stt import EngineTurns, LiveTranscriber, Segmenter
from stt import Transcript


def tone(seconds, amp=8000):
    n = int(seconds * VOICE_RATE)
    return array.array("h", (int(amp * math.sin(2 * math.pi * 440 * i / VOICE_RATE)) for i in range(n))).tobytes()


def quiet(seconds):
    return bytes(int(seconds * VOICE_RATE) * 2)


def feed_realtime(seg, audio, t0, chunk_s=0.2):
    """Feed audio in chunks as if it arrived in real time from t0; returns (utterances, end time)."""
    out, step = [], int(chunk_s * VOICE_RATE) * 2
    t = t0
    for i in range(0, len(audio), step):
        t += chunk_s
        out += seg.feed(audio[i:i + step], t)
    return out, t


class SegmenterTest(unittest.TestCase):
    def test_quiet_after_speech_ends_the_utterance_without_the_quiet(self):
        seg = Segmenter()
        got, _ = feed_realtime(seg, quiet(0.5) + tone(1.5) + quiet(1.0), 100.0)
        self.assertEqual(len(got), 1)
        self.assertAlmostEqual(got[0].seconds, 1.5, delta=0.05)
        self.assertAlmostEqual(got[0].start, 100.5, delta=0.05)

    def test_no_audio_arriving_ends_the_utterance(self):
        # dsd-fme writes nothing between calls, so the stream just stops.
        seg = Segmenter()
        got, t = feed_realtime(seg, tone(1.0), 0.0)
        self.assertEqual(got, [])
        self.assertEqual(seg.idle(t + 0.5), [])
        got = seg.idle(t + 0.9)
        self.assertEqual(len(got), 1)
        self.assertAlmostEqual(got[0].seconds, 1.0, delta=0.05)
        self.assertEqual(seg.idle(t + 5), [])

    def test_too_little_speech_is_dropped(self):
        seg = Segmenter()
        got, _ = feed_realtime(seg, tone(0.3) + quiet(1.0), 0.0)
        self.assertEqual(got, [])

    def test_long_speech_is_cut_at_the_limit(self):
        seg = Segmenter()
        got, _ = feed_realtime(seg, tone(30.0) + quiet(1.0), 0.0)
        self.assertEqual([round(u.seconds) for u in got], [25, 5])

    def test_short_pauses_stay_in_one_utterance(self):
        seg = Segmenter()
        got, _ = feed_realtime(seg, tone(1.0) + quiet(0.4) + tone(1.0) + quiet(1.0), 0.0)
        self.assertEqual(len(got), 1)
        self.assertAlmostEqual(got[0].seconds, 2.4, delta=0.05)


class EngineTurnsTest(unittest.TestCase):
    def test_live_goes_before_waiting_recordings(self):
        turns, order, release = EngineTurns(), [], threading.Event()

        def first():
            with turns.turn():
                release.wait(5)

        def job(name, live):
            with turns.turn(live=live):
                order.append(name)

        a = threading.Thread(target=first)
        a.start()
        time.sleep(0.05)
        b = threading.Thread(target=job, args=("recording", False))
        b.start()
        time.sleep(0.05)
        c = threading.Thread(target=job, args=("live", True))
        c.start()
        time.sleep(0.05)
        self.assertEqual(order, [])          # the running transcription is not interrupted
        release.set()
        for t in (a, b, c):
            t.join(5)
        self.assertEqual(order, ["live", "recording"])


class FakeRunner:
    def __init__(self):
        self.labels = ["446.0000M"]

    def live_labels(self):
        return list(self.labels)


class FakeHub:
    def __init__(self):
        self.out = Broadcast()

    def voice(self, label):
        return self.out


class LiveTranscriberTest(unittest.TestCase):
    def test_utterances_are_transcribed_and_following_stops_when_turned_off(self):
        hub, runner = FakeHub(), FakeRunner()
        enabled = threading.Event()
        enabled.set()
        heard, logs, seen_audio = [], [], []

        def transcribe(path):
            with wave.open(path) as w:
                seen_audio.append((w.getframerate(), w.getnchannels(), w.getnframes() / w.getframerate()))
            return Transcript("unit four to base", "en", 1.0, "stub")

        LiveTranscriber(hub, runner, enabled.is_set, transcribe, lambda *a: heard.append(a), logs.append)
        deadline = time.time() + 5
        while hub.out.listeners() == 0 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(hub.out.listeners(), 1)
        audio = tone(1.2)
        for i in range(0, len(audio), 1600):
            hub.out.publish(audio[i:i + 1600])
        deadline = time.time() + 5
        while not heard and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(heard), 1)
        label, utterance, transcript = heard[0]
        self.assertEqual((label, transcript.text), ("446.0000M", "unit four to base"))
        self.assertEqual(seen_audio[0][:2], (VOICE_RATE, 1))
        self.assertAlmostEqual(seen_audio[0][2], 1.2, delta=0.05)
        enabled.clear()
        deadline = time.time() + 5
        while hub.out.listeners() and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(hub.out.listeners(), 0)
        self.assertEqual(logs, [])

    def test_backlog_drops_the_oldest_utterance(self):
        t = LiveTranscriber.__new__(LiveTranscriber)
        logs = []
        t.jobs, t.log = live_stt.queue.Queue(), logs.append
        for n in range(live_stt.MAX_BACKLOG + 1):
            t._queue("446.0000M", live_stt.Utterance(float(n), tone(1.0)))
        self.assertEqual(t.jobs.qsize(), live_stt.MAX_BACKLOG)
        self.assertEqual(t.jobs.get()[1].start, 1.0)
        self.assertEqual(len(logs), 1)


if __name__ == "__main__":
    unittest.main()
