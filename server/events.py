"""Server-sent events: one bounded queue per connected browser.

publish() never blocks the caller (decoder threads, transcription workers): a client that
stops reading loses events instead of stalling the server, and resyncs from the REST API.
"""
import json
import queue
import threading


class EventBus:
    def __init__(self, queue_size=256):
        self._lock = threading.Lock()
        self._subscribers = set()
        self._queue_size = queue_size

    def subscribe(self):
        q = queue.Queue(maxsize=self._queue_size)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subscribers.discard(q)

    def has_subscribers(self):
        with self._lock:
            return bool(self._subscribers)

    def publish(self, kind, data):
        msg = format_event(kind, data)
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass


def format_event(kind, data):
    """One SSE frame; JSON never contains a raw newline, so a single data line is enough."""
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
