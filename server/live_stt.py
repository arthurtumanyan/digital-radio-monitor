"""Live speech to text: each recording channel's decoded voice is cut into utterances while it is being
recorded, and every utterance is transcribed as soon as it ends.

dsd-fme writes audio only while a call carries voice, so an utterance ends either after a stretch of quiet
audio or when no audio has arrived for a moment (the call ended). The recordings themselves are still
transcribed the usual way once they are finished; this only adds the running text.
"""
import array
import contextlib
import math
import os
import queue
import sys
import tempfile
import threading
import time
import wave
from typing import NamedTuple

from live import VOICE_RATE

FRAME_S = 0.02
VOICE_DBFS = -45.0       # a 20 ms frame at or above this level counts as speech
SEGMENT_GAP_S = 0.8      # this much quiet, or no audio at all, ends an utterance
SEGMENT_MAX_S = 25.0     # longer speech is cut here so text keeps coming during long calls
SEGMENT_MIN_S = 0.6      # utterances with less speech than this are not transcribed
MAX_BACKLOG = 4          # utterances waiting for the engine; older ones are dropped to stay live


class Utterance(NamedTuple):
    start: float         # wall clock time of its first speech frame
    audio: bytes         # s16le mono at VOICE_RATE

    @property
    def seconds(self):
        return len(self.audio) / 2 / VOICE_RATE


def frame_dbfs(frame):
    s = array.array("h", frame)
    if sys.byteorder != "little":
        s.byteswap()
    if not s:
        return -120.0
    power = sum(v * v for v in s) / len(s) / (32768.0 * 32768.0)
    return 10 * math.log10(power + 1e-12)


class Segmenter:
    """Cuts a live s16le mono stream into utterances."""

    def __init__(self, rate=VOICE_RATE):
        self.rate = rate
        self.frame_bytes = int(rate * FRAME_S) * 2
        self.pending = b""
        self.buf = bytearray()
        self.start = None
        self.voiced = 0          # speech frames in buf
        self.quiet = 0           # quiet frames at the end of buf
        self.last_data = None

    def feed(self, data, now):
        """Audio that arrived at `now`; returns the utterances it completed."""
        self.last_data = now
        data = self.pending + data
        whole = len(data) // self.frame_bytes * self.frame_bytes
        self.pending = data[whole:]
        done = []
        for i in range(0, whole, self.frame_bytes):
            frame = data[i:i + self.frame_bytes]
            loud = frame_dbfs(frame) >= VOICE_DBFS
            if not self.buf:
                if not loud:
                    continue                     # quiet before speech is not kept
                self.start = now - (whole - i) / 2 / self.rate
            self.buf += frame
            if loud:
                self.voiced += 1
                self.quiet = 0
            else:
                self.quiet += 1
            if self.quiet * FRAME_S >= SEGMENT_GAP_S or len(self.buf) / 2 / self.rate >= SEGMENT_MAX_S:
                done.extend(self._cut())
        return done

    def idle(self, now):
        """Called when nothing arrived: ends the utterance once the stream has been silent long enough."""
        if self.buf and now - self.last_data >= SEGMENT_GAP_S:
            self.pending = b""
            return self._cut()
        return []

    def _cut(self):
        audio = bytes(self.buf[:len(self.buf) - self.quiet * self.frame_bytes])
        enough = self.voiced * FRAME_S >= SEGMENT_MIN_S
        start = self.start
        self.buf = bytearray()
        self.start = None
        self.voiced = self.quiet = 0
        return [Utterance(start, audio)] if enough else []


class EngineTurns:
    """One transcription at a time. Live utterances go before recordings that are waiting for the engine
    (a transcription already running is never interrupted)."""

    def __init__(self):
        self._cv = threading.Condition()
        self._busy = False
        self._live_waiting = 0

    @contextlib.contextmanager
    def turn(self, live=False):
        with self._cv:
            if live:
                self._live_waiting += 1
            try:
                self._cv.wait_for(lambda: not self._busy and (live or self._live_waiting == 0))
            finally:
                if live:
                    self._live_waiting -= 1
            self._busy = True
        try:
            yield
        finally:
            with self._cv:
                self._busy = False
                self._cv.notify_all()


def write_wav(path, audio, rate=VOICE_RATE):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio)


class LiveTranscriber:
    """While `enabled()` is true, follows the voice of every channel the runner is recording and hands each
    utterance to `transcribe(path)` (returns a Transcript, or None when no engine is available).
    `publish(label, utterance, transcript)` receives the results."""

    def __init__(self, hub, runner, enabled, transcribe, publish, log):
        self.hub = hub
        self.runner = runner
        self.enabled = enabled
        self.transcribe = transcribe
        self.publish = publish
        self.log = log
        self.jobs = queue.Queue()
        self.followers = {}               # label -> (thread, stop event)
        threading.Thread(target=self._manage, daemon=True, name="live-stt-manage").start()
        threading.Thread(target=self._work, daemon=True, name="live-stt-work").start()

    def _manage(self):
        while True:
            want = set(self.runner.live_labels()) if self.enabled() else set()
            for label, (thread, stop) in list(self.followers.items()):
                if label not in want or not thread.is_alive():
                    stop.set()
                    del self.followers[label]
            for label in want - self.followers.keys():
                stop = threading.Event()
                thread = threading.Thread(target=self._follow, args=(label, stop), daemon=True,
                                          name=f"live-stt-{label}")
                self.followers[label] = (thread, stop)
                thread.start()
            time.sleep(1)

    def _follow(self, label, stop):
        out = self.hub.voice(label)
        if out is None:
            return
        q = out.subscribe()
        seg = Segmenter()
        try:
            while not stop.is_set():
                try:
                    data = q.get(timeout=0.2)
                except queue.Empty:
                    data = b""
                if data is None:
                    break
                now = time.time()
                for u in (seg.feed(data, now) if data else seg.idle(now)):
                    self._queue(label, u)
        finally:
            out.unsubscribe(q)

    def _queue(self, label, utterance):
        self.jobs.put((label, utterance))
        while self.jobs.qsize() > MAX_BACKLOG:
            try:
                old_label, old = self.jobs.get_nowait()
            except queue.Empty:
                break
            self.log(f"[system] Live transcription is behind: skipped {old.seconds:.1f} s of speech on {old_label}")

    def _work(self):
        unavailable_logged = False
        while True:
            label, u = self.jobs.get()
            with tempfile.TemporaryDirectory(prefix="dsd-live-") as tmp:
                path = os.path.join(tmp, "utterance.wav")
                write_wav(path, u.audio)
                try:
                    t = self.transcribe(path)
                except Exception as e:
                    self.log(f"[error] Live transcription failed on {label}: {e}")
                    continue
            if t is None:
                if not unavailable_logged:
                    self.log("[system] Live transcription is on but no speech engine is available")
                    unavailable_logged = True
                continue
            unavailable_logged = False
            if t.text.strip():
                self.publish(label, u, t)
