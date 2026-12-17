"""Run from server/:  python3 -m unittest test_events"""
import json
import unittest
from events import EventBus, format_event


class EventBusTests(unittest.TestCase):
    def test_frame_format(self):
        frame = format_event("transcript", {"text": "line one\nline two", "city": "Երևան"})
        head, data, end = frame.decode("utf-8").split("\n", 2)
        self.assertEqual(head, "event: transcript")
        self.assertTrue(data.startswith("data: "))
        self.assertEqual(json.loads(data[6:]), {"text": "line one\nline two", "city": "Երևան"})
        self.assertEqual(end, "\n")

    def test_every_subscriber_gets_each_event(self):
        bus = EventBus()
        a, b = bus.subscribe(), bus.subscribe()
        bus.publish("alert", {"n": 1})
        self.assertEqual(a.get_nowait(), b.get_nowait())
        bus.unsubscribe(a)
        bus.publish("alert", {"n": 2})
        self.assertTrue(a.empty())
        self.assertIn(b'"n": 2', b.get_nowait())
        bus.unsubscribe(b)
        self.assertFalse(bus.has_subscribers())

    def test_slow_reader_drops_instead_of_blocking(self):
        bus = EventBus(queue_size=2)
        q = bus.subscribe()
        for i in range(5):
            bus.publish("status", {"i": i})
        self.assertEqual(q.qsize(), 2)
        self.assertIn(b'"i": 0', q.get_nowait())


if __name__ == "__main__":
    unittest.main()
