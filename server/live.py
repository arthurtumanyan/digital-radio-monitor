"""Live listening while recording continues.

Three kinds of live stream, all served as raw little-endian bytes over a long HTTP response:

- voice: the decoded speech of a recorded channel, read from the WAV file dsd-fme is writing right now
  (8 kHz mono s16). Following the file means the recorder is never touched.
- tap: narrow FM audio of any frequency inside the capture window (multi-channel mode only), from an extra
  csdr chain on the running fan-out (8 kHz mono s16). Taps are not recorded.
- spectrum: the whole capture window as SPECTRUM_BINS bytes per frame (dB * 2 + 240, clamped to 0..255).

Readers that fall behind lose data instead of slowing anyone down.
"""
import array
import itertools
import math
import os
import queue
import struct
import sys
import threading
import time

from channelizer import (SAMPLE_RATE, SPECTRUM_BINS, freq_to_hz, spawn_chain, spectrum_commands,
                         stop_chain, tap_commands, write_chunk)

VOICE_RATE = 8000
MAX_TAPS = 2
TAP_EDGE_HZ = 40000          # keep a tap's channel filter inside the captured band
TAP_IDLE_S = 15              # a tap nobody listens to is closed after this long
VOICE_GONE_S = 30            # a voice stream ends when its channel has had no recording for this long
READ_CHUNK = 3200            # 0.2 s of 8 kHz s16 mono


class Broadcast:
    """Bounded queue per reader; None in a queue means the stream has ended."""

    def __init__(self, queue_size=50):
        self._lock = threading.Lock()
        self._queues = set()
        self._size = queue_size
        self.closed = False
        self.idle_since = time.time()

    def subscribe(self):
        q = queue.Queue(maxsize=self._size)
        with self._lock:
            if self.closed:
                q.put(None)
            self._queues.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._queues.discard(q)
            if not self._queues:
                self.idle_since = time.time()

    def listeners(self):
        with self._lock:
            return len(self._queues)

    def publish(self, data):
        with self._lock:
            targets = list(self._queues)
        for q in targets:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    def close(self):
        with self._lock:
            self.closed = True
            targets = list(self._queues)
        for q in targets:
            while True:
                try:
                    q.put_nowait(None)
                    break
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass


def downmix(data, channels):
    """s16le frames -> s16le mono. dsd-fme writes TDMA slot 1 left and slot 2 right, so the slots are summed."""
    if channels == 1:
        return data
    s = array.array("h", data)
    if sys.byteorder != "little":
        s.byteswap()
    out = array.array("h", (max(-32768, min(32767, a + b)) for a, b in zip(s[0::2], s[1::2])))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class WavTail:
    """Follow a PCM WAV file that another process is still writing (its header sizes are not final yet)."""

    def __init__(self, path):
        self.path = path
        self.fh = open(path, "rb")
        self.data_offset = None
        self.channels = 0
        self.rate = 0
        self.bits = 0
        self.pending = b""

    def close(self):
        self.fh.close()

    def _parse_header(self):
        self.fh.seek(0)
        head = self.fh.read(4096)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            return False
        pos, fmt = 12, None
        while pos + 8 <= len(head):
            cid, size = head[pos:pos + 4], struct.unpack("<I", head[pos + 4:pos + 8])[0]
            if cid == b"fmt " and pos + 24 <= len(head):
                fmt = struct.unpack("<HHIIHH", head[pos + 8:pos + 24])
            elif cid == b"data":
                if not fmt:
                    return False
                tag, self.channels, self.rate, _, _, self.bits = fmt
                if tag not in (1, 0xFFFE):
                    raise ValueError(f"unsupported WAV encoding {tag}")
                self.data_offset = pos + 8
                self.fh.seek(self.data_offset)
                return True
            pos += 8 + size + (size & 1)
        return False

    def read(self):
        """New audio as s16le mono at the file's rate; b'' when nothing new has been written yet."""
        if self.data_offset is None and not self._parse_header():
            return b""
        if self.bits != 16 or self.channels not in (1, 2):
            raise ValueError(f"unsupported WAV layout: {self.channels} ch, {self.bits} bit")
        data = self.pending + self.fh.read(READ_CHUNK * self.channels * 4)
        frame = 2 * self.channels
        cut = len(data) - len(data) % frame
        self.pending = data[cut:]
        return downmix(data[:cut], self.channels) if cut else b""


class VoiceStream:
    """Decoded speech of one recorded channel, following the runner's current file across rotations."""

    def __init__(self, label, current_path):
        self.label = label
        self.current_path = current_path          # callable: label -> path of the file being written, or None
        self.out = Broadcast()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        tail, last_seen = None, time.time()
        try:
            while self.out.listeners() or time.time() - self.out.idle_since < 5:
                path = self.current_path(self.label)
                if path:
                    last_seen = time.time()
                elif time.time() - last_seen > VOICE_GONE_S:
                    break
                if tail and path != tail.path:
                    rest = tail.read()             # the finished file may still hold the last few frames
                    if rest:
                        self.out.publish(rest)
                    tail.close()
                    tail = None
                if tail is None and path:
                    try:
                        tail = WavTail(path)
                    except OSError:
                        tail = None
                data = b""
                if tail:
                    try:
                        data = tail.read()
                    except ValueError:
                        break
                    if data and tail.rate != VOICE_RATE:
                        break
                if data:
                    self.out.publish(data)
                else:
                    time.sleep(0.1)
        finally:
            if tail:
                tail.close()
            self.out.close()


class _ChainFeed:
    """An extra csdr chain on the running fan-out; its output is read by a thread and broadcast."""

    def __init__(self, source, frame_bytes):
        self.source = source
        self.frame_bytes = frame_bytes
        self.out = Broadcast()
        self.procs, self.stdin_fd, self.stdout = [], None, None
        self.dropped = 0

    def feed(self, chunk):
        if not write_chunk(self.stdin_fd, chunk):
            self.dropped += 1

    def _start(self, cmds, pass_fds=()):
        self.procs, self.stdin_fd, self.stdout = spawn_chain(cmds, pass_fds)
        threading.Thread(target=self._pump, daemon=True).start()
        self.source.attach(self)

    def _pump(self):
        fd, buf = self.stdout.fileno(), b""
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            buf += data
            n = len(buf) - len(buf) % self.frame_bytes
            if n:
                self.out.publish(self.convert(buf[:n]))
                buf = buf[n:]
        self.out.close()

    def convert(self, data):
        return data

    def stop(self):
        self.source.detach(self)
        stop_chain(self.procs)
        self.out.close()


class TapFeed(_ChainFeed):
    _ids = itertools.count(1)

    def __init__(self, source, center_hz, hz, squelch_db):
        super().__init__(source, 2)
        self.id = next(self._ids)
        self.hz = hz
        self.level_db = None
        sq_r, self._sq_w = os.pipe()
        self._sm_r, sm_w = os.pipe()
        try:
            self._start(tap_commands(hz - center_hz, sq_r, sm_w), pass_fds=(sq_r, sm_w))
        except Exception:
            os.close(self._sq_w)
            os.close(self._sm_r)
            raise
        finally:
            os.close(sq_r)
            os.close(sm_w)
        self.set_squelch(squelch_db)
        threading.Thread(target=self._read_smeter, daemon=True).start()

    def set_squelch(self, db):
        """None or 0 opens the squelch; otherwise audio passes only while the channel power is above `db` dBFS."""
        self.squelch_db = float(db) if db else None
        level = 0 if self.squelch_db is None else 10 ** (self.squelch_db / 10)
        try:
            os.write(self._sq_w, f"{level:g}\n".encode())
        except OSError:
            pass

    def _read_smeter(self):
        buf = b""
        while True:
            try:
                data = os.read(self._sm_r, 4096)
            except OSError:
                break
            if not data:
                break
            buf += data
            *lines, buf = buf.split(b"\n")
            for line in lines[-1:]:
                try:
                    p = float(line)
                except ValueError:
                    continue
                self.level_db = round(10 * math.log10(p), 1) if p > 0 else -150.0
        os.close(self._sm_r)

    def stop(self):
        super().stop()
        try:
            os.close(self._sq_w)
        except OSError:
            pass

    def info(self):
        return {"id": self.id, "frequency_hz": self.hz, "frequency": f"{self.hz / 1e6:.4f}M",
                "squelch_db": self.squelch_db, "level_db": self.level_db, "listeners": self.out.listeners()}


class SpectrumFeed(_ChainFeed):
    def __init__(self, source):
        super().__init__(source, SPECTRUM_BINS * 4)
        self._start(spectrum_commands())

    def convert(self, data):
        vals = array.array("f", data)
        if sys.byteorder != "little":
            vals.byteswap()
        return bytes(max(0, min(255, int(v * 2 + 240))) for v in vals)


class LiveHub:
    """Owns every live stream. `runner` gives the capture state; streams end when the capture they hang on goes away."""

    def __init__(self, runner, log):
        self.runner = runner
        self.log = log
        self.lock = threading.Lock()
        self.voices = {}
        self.taps = {}
        self.spectrum = None
        threading.Thread(target=self._reaper, daemon=True).start()

    # Voice ------------------------------------------------------------------------------------------
    def voice(self, label):
        """Broadcast of a recorded channel's decoded speech, or None when that channel is not recording."""
        with self.lock:
            v = self.voices.get(label)
            if v and not v.out.closed:
                return v.out
            if not self.runner.current_wav(label):
                return None
            v = self.voices[label] = VoiceStream(label, self.runner.current_wav)
            return v.out

    # Taps -------------------------------------------------------------------------------------------
    def window(self):
        """(source, center_hz) of the running multi-channel capture, or (None, None)."""
        return self.runner.capture()

    def add_tap(self, frequency, squelch_db=None):
        source, center = self.window()
        if source is None:
            raise LookupError("Listening to other frequencies needs multi-channel capture running")
        hz = freq_to_hz(frequency)
        half = SAMPLE_RATE // 2 - TAP_EDGE_HZ
        if abs(hz - center) > half:
            raise ValueError(f"{hz / 1e6:.4f} MHz is outside the captured band "
                             f"{(center - half) / 1e6:.4f}-{(center + half) / 1e6:.4f} MHz")
        with self.lock:
            for t in self.taps.values():
                if t.hz == hz:
                    return t
            if len(self.taps) >= MAX_TAPS:
                raise OverflowError(f"At most {MAX_TAPS} frequencies can be listened to at once")
            tap = TapFeed(source, center, hz, squelch_db)
            self.taps[tap.id] = tap
        self.log(f"[system] Listening tap opened on {hz / 1e6:.4f} MHz")
        return tap

    def tap(self, tap_id):
        with self.lock:
            return self.taps.get(tap_id)

    def remove_tap(self, tap_id):
        with self.lock:
            tap = self.taps.pop(tap_id, None)
        if tap:
            tap.stop()
            self.log(f"[system] Listening tap closed on {tap.hz / 1e6:.4f} MHz")
        return tap is not None

    def tap_list(self):
        with self.lock:
            return [t.info() for t in self.taps.values()]

    # Spectrum ---------------------------------------------------------------------------------------
    def spectrum_feed(self):
        """(broadcast, center_hz) of the capture window's spectrum, or (None, None) outside multi-channel mode."""
        source, center = self.window()
        if source is None:
            return None, None
        with self.lock:
            if self.spectrum is None or self.spectrum.source is not source or self.spectrum.out.closed:
                if self.spectrum:
                    self.spectrum.stop()
                self.spectrum = SpectrumFeed(source)
            return self.spectrum.out, center

    # Housekeeping -----------------------------------------------------------------------------------
    def _reaper(self):
        while True:
            time.sleep(1)
            source, _ = self.window()
            now = time.time()
            with self.lock:
                stale = [t for t in self.taps.values() if t.source is not source
                         or (not t.out.listeners() and now - t.out.idle_since > TAP_IDLE_S)]
                spec = self.spectrum
                if spec and (spec.source is not source or (not spec.out.listeners() and now - spec.out.idle_since > 5)):
                    self.spectrum = None
                else:
                    spec = None
                for label in [k for k, v in self.voices.items() if v.out.closed]:
                    del self.voices[label]
            for t in stale:
                self.remove_tap(t.id)
            if spec:
                spec.stop()

    def close(self):
        with self.lock:
            taps, self.taps = list(self.taps.values()), {}
            spec, self.spectrum = self.spectrum, None
        for t in taps:
            t.stop()
        if spec:
            spec.stop()
