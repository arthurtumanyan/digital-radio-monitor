"""Multi-channel capture: one RTL-SDR -> csdr channelizer chains -> TCP -> one dsd-fme per channel.

rtl_sdr (wideband IQ) -> fan-out -> per channel [csdr shift/decimate/FM-demod] -> 48 kHz s16 audio
-> local TCP server (dsd-fme connects with `-i tcp:127.0.0.1:<port>`).

The chains and the SDR stay up across dsd-fme restarts (file rotation); only dsd-fme is respawned,
the TCP feeder discards audio while no decoder is connected.
"""
import fcntl
import math
import operator
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from array import array
from collections import deque

SAMPLE_RATE = 960000            # /20 -> 48 kHz exactly
AUDIO_RATE = 48000
MAX_SPAN_HZ = 700000            # usable window of an RTL-SDR at 960 kS/s, with margin
DC_GUARD_HZ = 20000             # keep channels away from the tuner's DC spike
IMAGE_GUARD_HZ = 25000          # keep each channel's IQ-imbalance mirror (2*center - f) off the other channels
CENTER_STEP_HZ = 5000
BASE_PORT = 7355                # dsd-fme's default TCP input port
CHUNK = 4096                    # == PIPE_BUF: non-blocking pipe writes of this size are atomic
PIPE_SIZE = 1 << 20
F_SETPIPE_SZ = 1031
F_GETPIPE_SZ = 1032
PIPE_RETRY_S = 5               # how often a channel whose input pipe stayed small tries to grow it again
TAP_RATE = 8000                 # analog listening taps: 8 kHz mono, like the decoded recordings
SPECTRUM_BINS = 1024
SPECTRUM_FPS = 10
BANDWIDTHS_KHZ = (8, 12, 16, 24)      # per-channel IF filter widths; 12 kHz is what dsd-fme's own rtl input used
DEFAULT_BANDWIDTH_KHZ = 12
BLOCK_SAMPLES = AUDIO_RATE // 10      # level/squelch decisions every 100 ms of baseband
BLOCK_BYTES = BLOCK_SAMPLES * 8       # complex float32
SQUELCH_MIN_DB = -150.0


class PlanError(ValueError):
    pass


def freq_to_hz(value):
    """'446.2250M' / '144.150k' / '446225000' -> int Hz."""
    s = str(value).strip()
    mult = 1.0
    if s[-1:] in ("M", "m"):
        mult, s = 1e6, s[:-1]
    elif s[-1:] in ("K", "k"):
        mult, s = 1e3, s[:-1]
    elif s[-1:] in ("G", "g"):
        mult, s = 1e9, s[:-1]
    try:
        return int(round(float(s) * mult))
    except ValueError:
        raise PlanError(f"Invalid frequency: {value!r}")


def parse_squelch(value, freq="?"):
    """Squelch threshold in dB (same scale as the live level meter); None/''/absent = off."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise PlanError(f"channel {freq}: squelch_db must be a number")
    if not (SQUELCH_MIN_DB <= v < 0):
        raise PlanError(f"channel {freq}: squelch_db must be between {SQUELCH_MIN_DB:.0f} and 0 dB (leave empty to disable)")
    return round(v, 1)


def parse_bandwidth(value, freq="?"):
    """Channel filter width in kHz, one of BANDWIDTHS_KHZ; None/''/0 = default."""
    try:
        bw = int(value or DEFAULT_BANDWIDTH_KHZ)
    except (TypeError, ValueError):
        raise PlanError(f"channel {freq}: bandwidth_khz must be one of {list(BANDWIDTHS_KHZ)}")
    if bw not in BANDWIDTHS_KHZ:
        raise PlanError(f"channel {freq}: bandwidth_khz must be one of {list(BANDWIDTHS_KHZ)}")
    return bw


def channel_enabled(ch):
    """`enabled` defaults to true; accepts JSON booleans and the usual false-ish strings."""
    v = ch.get("enabled", True)
    if isinstance(v, str):
        return v.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(v)


def canonical_freq(value):
    """Spell frequencies like the existing recordings do: MHz with at least 4 decimals ('446.3' / '446.3M' -> '446.3000M').
    Other units and longer precision are kept as typed."""
    s = str(value).strip()
    m = re.fullmatch(r"(\d+)(?:\.(\d*))?([kKmMgG]?)", s)
    if not m:
        return s
    whole, frac, unit = m.group(1), m.group(2) or "", m.group(3)
    if unit in ("", "m", "M"):
        return f"{whole}.{frac.ljust(4, '0')}M"
    return s


def pick_center(hzs):
    """Capture center for the given channel frequencies, nearest to their midpoint, such that
    - no channel sits on the DC spike (DC_GUARD_HZ),
    - every channel stays inside the usable window,
    - no channel's mirror image (the RTL-SDR's IQ imbalance only rejects it by ~25-40 dB) falls on another channel.
    Plain midpoint centering puts two channels exactly on each other's image, so strong traffic on one is also
    "decoded" on the other. If no such center exists, the image rule is dropped (recording must not stop)."""
    mid = (min(hzs) + max(hzs)) // 2
    reach = MAX_SPAN_HZ // 2 + 50000

    def ok(cand, images):
        if any(abs(f - cand) < DC_GUARD_HZ or abs(f - cand) > reach for f in hzs):
            return False
        return not images or all(abs(2 * cand - f - g) >= IMAGE_GUARD_HZ
                                 for i, f in enumerate(hzs) for j, g in enumerate(hzs) if i != j)

    steps = [0] + [s * k for k in range(1, reach // CENTER_STEP_HZ + 1) for s in (CENTER_STEP_HZ, -CENTER_STEP_HZ)]
    for images in (True, False):
        for d in steps:
            if ok(mid + d, images):
                return mid + d
    raise PlanError("cannot place the capture center away from every channel (DC spike)")


def plan_channels(channels, decoder_modes):
    """Validate the `channels` setting and compute the capture plan.

    Every configured channel is validated, but only *enabled* ones (`"enabled": false` disables) are planned:
    a disabled channel costs nothing (no csdr chain, no decoder, and it does not widen the capture span).
    Returns {"center_hz": int|None, "channels": [{freq, mode, hz, offset_hz, port, trim_hz}]}; with no enabled
    channel center_hz is None and channels is empty (no SDR process should run).
    Raises PlanError with a human-readable reason.
    """
    if not isinstance(channels, list) or not channels:
        raise PlanError("channels must be a non-empty list")
    items, seen = [], set()
    for i, ch in enumerate(channels):
        if not isinstance(ch, dict) or "frequency" not in ch:
            raise PlanError(f"channel {i}: needs a 'frequency'")
        freq = canonical_freq(ch["frequency"])
        hz = freq_to_hz(freq)
        mode = str(ch.get("decoder_mode", "dmr")).strip().lower()
        if mode not in decoder_modes:
            raise PlanError(f"channel {freq}: unknown decoder_mode {mode!r}")
        if hz in seen:
            raise PlanError(f"duplicate channel {freq}")
        seen.add(hz)
        try:
            trim = int(ch.get("trim_hz", 0))
        except (TypeError, ValueError):
            raise PlanError(f"channel {freq}: trim_hz must be an integer")
        items.append({"freq": freq, "mode": mode, "hz": hz, "trim_hz": trim, "enabled": channel_enabled(ch),
                      "bandwidth_khz": parse_bandwidth(ch.get("bandwidth_khz"), freq),
                      "squelch_db": parse_squelch(ch.get("squelch_db"), freq)})

    items = [c for c in items if c["enabled"]]
    if not items:
        return {"center_hz": None, "channels": []}
    lo = min(c["hz"] for c in items)
    hi = max(c["hz"] for c in items)
    if hi - lo > MAX_SPAN_HZ:
        raise PlanError(f"channels span {(hi - lo) / 1e3:.0f} kHz, max {MAX_SPAN_HZ / 1e3:.0f} kHz for one dongle")
    center = pick_center([c["hz"] for c in items])
    for n, c in enumerate(items):
        c["offset_hz"] = c["hz"] + c["trim_hz"] - center
        c["port"] = BASE_PORT + n
    return {"center_hz": center, "channels": items}


def _select_stages(offset_hz):
    """u8 IQ @960k -> complex float @48k centred on the channel."""
    return [
        ["csdr", "convert_u8_f"],
        ["csdr", "shift_addition_cc", repr(-offset_hz / SAMPLE_RATE)],
        ["csdr", "fir_decimate_cc", "5", "0.05", "HAMMING"],
        ["csdr", "fir_decimate_cc", "4", "0.1", "HAMMING"],
    ]


def chain_iq_commands(offset_hz, bandwidth_khz=DEFAULT_BANDWIDTH_KHZ):
    """Decoder chain, stage 1: u8 IQ @960k -> complex float @48k, channel-filtered to `bandwidth_khz`."""
    half = repr(bandwidth_khz / 2 / (AUDIO_RATE / 1000))            # normalized to the 48 kHz rate
    return _select_stages(offset_hz) + [
        ["csdr", "bandpass_fir_fft_cc", "-" + half, half, "0.05"],
    ]


def chain_audio_commands():
    """Decoder chain, stage 2: complex @48k -> FM discriminator -> s16 audio @48k (what dsd-fme reads over TCP)."""
    return [["csdr", "fmdemod_quadri_cf"], ["csdr", "convert_f_s16"]]


def block_level_db(block):
    """Mean power of a block of complex float32 samples, in dB (relative units, same scale as squelch_db)."""
    a = array("f")
    a.frombytes(block)
    n = max(1, len(a) // 2)
    return 10.0 * math.log10(sum(map(operator.mul, a, a)) / n + 1e-12)


class SquelchGate:
    """Level gate with pre-roll and hang time. Pure logic (no I/O): feed it (level_db, block), it returns the
    blocks to forward. threshold None = always open. While closed, the last `preroll` blocks are kept and released
    when the gate opens, so the start of a transmission is not clipped; it stays open `hang` blocks after the level
    drops so short pauses inside a call do not chop it up."""

    def __init__(self, threshold_db=None, hang=15, preroll=5):
        self.threshold_db = threshold_db
        self.open = threshold_db is None
        self.hang = hang
        self._left = 0
        self._pre = deque(maxlen=preroll)

    def set_threshold(self, threshold_db):
        self.threshold_db = threshold_db
        if threshold_db is None:
            self.open = True
            self._pre.clear()

    def process(self, level_db, block):
        thr = self.threshold_db
        if thr is None:
            self.open = True
            return [block]
        if level_db >= thr:
            self._left = self.hang
            if self.open:
                return [block]
            self.open = True
            out = list(self._pre) + [block]
            self._pre.clear()
            return out
        if self.open:
            self._left -= 1
            if self._left > 0:
                return [block]
            self.open = False
        self._pre.append(block)
        return []


def tap_commands(offset_hz, squelch_fd, smeter_fd):
    """Analog listening: u8 IQ @960k -> narrow FM audio, s16 mono @8 kHz.
    The squelch level is read from `squelch_fd`; the channel power is written to `smeter_fd` ~10 times a second."""
    return _select_stages(offset_hz) + [
        ["csdr", "bandpass_fir_fft_cc", "-0.125", "0.125", "0.02"],          # +-6 kHz channel
        ["csdr", "squelch_and_smeter_cc", "--fd", str(squelch_fd), "--outfifo", f"/dev/fd/{smeter_fd}", "5", "4"],
        ["csdr", "fmdemod_quadri_cf"],
        ["csdr", "limit_ff"],
        ["csdr", "deemphasis_nfm_ff", "48000"],
        ["csdr", "fractional_decimator_ff", str(AUDIO_RATE // TAP_RATE)],
        ["csdr", "convert_f_s16"],
    ]


def spectrum_commands():
    """Whole capture window: u8 IQ @960k -> SPECTRUM_BINS float32 dB values per frame, lowest frequency first."""
    return [
        ["csdr", "convert_u8_f"],
        ["csdr", "fft_cc", str(SPECTRUM_BINS), str(SAMPLE_RATE // SPECTRUM_FPS)],
        ["csdr", "logpower_cf", "-70"],
        ["csdr", "fft_exchange_sides_ff", str(SPECTRUM_BINS)],
    ]


def grow_pipe(fd, size=PIPE_SIZE):
    """Ask for a `size` pipe buffer; returns the size actually in place (0 if unknown).
    The kernel refuses to enlarge pipes once a user's pipes exceed fs.pipe-user-pages-soft (64 MB by default,
    shared by every process of that uid, other containers included); csdr enlarges its own pipes too, so a few
    channels plus listening taps get close. A small input pipe overflows on every scheduling hiccup and the fan-out
    then drops most of the channel's IQ, so callers check the result."""
    try:
        fcntl.fcntl(fd, F_SETPIPE_SZ, size)
    except OSError:
        pass
    try:
        return fcntl.fcntl(fd, F_GETPIPE_SZ)
    except OSError:
        return 0


def spawn_chain(cmds, pass_fds=()):
    """Start a csdr pipeline. Returns (procs, stdin fd of the first stage in non-blocking mode, stdout of the last)."""
    procs, prev_out = [], None
    for i, cmd in enumerate(cmds):
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if i == 0 else prev_out,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            pass_fds=pass_fds,
        )
        if prev_out is not None:
            prev_out.close()       # the next stage owns the read end now
        prev_out = p.stdout
        procs.append(p)
    stdin_fd = procs[0].stdin.fileno()
    grow_pipe(stdin_fd)
    os.set_blocking(stdin_fd, False)
    return procs, stdin_fd, prev_out


def stop_chain(procs):
    for p in procs:
        try:
            p.terminate()
        except OSError:
            pass
    for p in procs:
        try:
            p.wait(timeout=2)
        except Exception:
            try:
                p.kill()
            except OSError:
                pass


def write_chunk(fd, chunk):
    """Non-blocking write of one IQ chunk into a chain; False when the chain is behind and the chunk was dropped."""
    try:
        os.write(fd, chunk)
    except BlockingIOError:
        return False
    except (BrokenPipeError, OSError):
        pass
    return True


def missing_binaries():
    return [b for b in ("rtl_sdr", "csdr") if not shutil.which(b)]


class ChannelFeed:
    """Per-channel pipeline + TCP server handing its audio to the current dsd-fme client.

    IQ (fan-out) -> csdr stage 1 -> [python: level meter + squelch gate] -> csdr stage 2 -> TCP -> dsd-fme
    """

    def __init__(self, ch, log):
        self.ch = ch
        self.log = log
        self.procs_a = []
        self.procs_b = []
        self.stdin_fd = None
        self.client = None
        self.client_lock = threading.Lock()
        self.dropped = 0
        self.audio_bytes = 0
        self.pipe_size = 0
        self._pipe_retry = 0.0
        self.level_db = None
        self.levels = deque(maxlen=600)          # last 60 s of 100 ms levels, for the noise-floor estimate
        self.gate = SquelchGate(ch.get("squelch_db"))
        self.stop_flag = False
        self._accept_thread = None
        self._mid_thread = None
        self._pump_thread = None
        self.server = self._bind(ch["port"])

    @property
    def procs(self):
        return self.procs_a + self.procs_b

    @staticmethod
    def _bind(port, attempts=10):
        """Bind the channel's listener; retry briefly because a previous instance may still be closing."""
        for i in range(attempts):
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                srv.bind(("127.0.0.1", port))
            except OSError:
                srv.close()
                if i == attempts - 1:
                    raise
                time.sleep(0.5)
                continue
            srv.listen(1)
            srv.settimeout(0.5)
            return srv

    def start(self):
        self.procs_a, self.stdin_fd, self.iq_out = spawn_chain(
            chain_iq_commands(self.ch["offset_hz"], self.ch.get("bandwidth_khz", DEFAULT_BANDWIDTH_KHZ)))
        self.procs_b, self._sink_fd, self.audio_out = spawn_chain(chain_audio_commands())
        os.set_blocking(self._sink_fd, True)     # the gate thread may wait for stage 2; the fan-out never does
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._mid_thread = threading.Thread(target=self._mid_loop, daemon=True)
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        for t in (self._accept_thread, self._mid_thread, self._pump_thread):
            t.start()
        self.pipe_size = min(grow_pipe(self.stdin_fd), grow_pipe(self._sink_fd))
        if self.pipe_size < PIPE_SIZE:
            self.log(f"[system] {self.ch['freq']}: pipe buffer is {self.pipe_size // 1024} KB, not {PIPE_SIZE // 1024} KB "
                     f"(fs.pipe-user-pages-soft reached?); IQ will be dropped until it can be enlarged")

    def feed(self, chunk):
        """Called by the fan-out for every IQ chunk. Never blocks; drops whole chunks if the chain is behind."""
        if not write_chunk(self.stdin_fd, chunk):
            self.dropped += 1
            if self.pipe_size < PIPE_SIZE:
                self._retry_grow()

    def _retry_grow(self):
        """A pipe that could not be enlarged at start-up is retried every few seconds while the channel drops data."""
        now = time.monotonic()
        if now - self._pipe_retry < PIPE_RETRY_S:
            return
        self._pipe_retry = now
        self.pipe_size = min(grow_pipe(self.stdin_fd), grow_pipe(self._sink_fd))
        if self.pipe_size >= PIPE_SIZE:
            self.log(f"[system] {self.ch['freq']}: pipe buffer enlarged to {PIPE_SIZE // 1024} KB after {self.dropped} dropped chunks")

    def alive(self):
        return all(p.poll() is None for p in self.procs) and \
            (self._mid_thread is None or self._mid_thread.is_alive())

    def set_squelch(self, threshold_db):
        """Live squelch change (no restart)."""
        self.ch["squelch_db"] = threshold_db
        self.gate.set_threshold(threshold_db)

    def noise_floor_db(self):
        """Quiet-level estimate: 10th percentile of the last minute of block levels."""
        lv = sorted(self.levels)
        return round(lv[len(lv) // 10], 1) if len(lv) >= 20 else None

    def _mid_loop(self):
        """Measure every 100 ms block, run it through the squelch gate, forward what passes to stage 2."""
        fd = self.iq_out.fileno()
        buf = bytearray()
        while not self.stop_flag:
            try:
                data = os.read(fd, 65536)
            except OSError:
                return
            if not data:
                return
            buf += data
            while len(buf) >= BLOCK_BYTES:
                block = bytes(buf[:BLOCK_BYTES])
                del buf[:BLOCK_BYTES]
                level = block_level_db(block)
                self.level_db = round(level, 1)
                self.levels.append(level)
                for out in self.gate.process(level, block):
                    view = memoryview(out)
                    try:
                        while view:
                            view = view[os.write(self._sink_fd, view):]
                    except OSError:
                        return

    def _accept_loop(self):
        while not self.stop_flag:
            try:
                conn, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(5)
            with self.client_lock:
                if self.client:
                    try:
                        self.client.close()
                    except OSError:
                        pass
                self.client = conn

    def _pump_loop(self):
        fd = self.audio_out.fileno()
        while not self.stop_flag:
            try:
                data = os.read(fd, 8192)
            except OSError:
                return
            if not data:
                return
            self.audio_bytes += len(data)
            with self.client_lock:
                conn = self.client
            if conn is None:
                continue
            try:
                conn.sendall(data)
            except OSError:
                with self.client_lock:
                    if self.client is conn:
                        self.client = None
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self):
        self.stop_flag = True
        stop_chain(self.procs)
        with self.client_lock:
            if self.client:
                try:
                    self.client.close()
                except OSError:
                    pass
                self.client = None
        # Let the accept loop notice stop_flag (<= 0.5 s) before closing: closing a listening socket
        # while another thread is blocked in accept() would keep the port bound and break an immediate restart.
        if self._accept_thread:
            self._accept_thread.join(timeout=2)
        try:
            self.server.close()
        except OSError:
            pass


class SdrSource:
    """rtl_sdr process (or a paced file replay for tests) fanned out to every ChannelFeed."""

    def __init__(self, plan, settings, feeds, log, replay_file=None):
        self.plan = plan
        self.settings = settings
        self.feeds = feeds
        self.log = log
        self.replay_file = replay_file
        self._feeds_lock = threading.Lock()
        self.proc = None
        self.last_data = time.time()
        self.stop_flag = False
        self.thread = None

    def start(self):
        if self.replay_file:
            self.thread = threading.Thread(target=self._replay_loop, daemon=True)
        else:
            s = self.settings
            cmd = ["rtl_sdr", "-d", str(s.get("device_index", 0)),
                   "-f", str(self.plan["center_hz"]), "-s", str(SAMPLE_RATE),
                   "-g", str(s.get("gain", 0)), "-p", str(s.get("ppm", 0)), "-"]
            self.log(f"> {' '.join(cmd)}")
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            self.thread = threading.Thread(target=self._read_loop, daemon=True)
        self.thread.start()

    def attach(self, feed):
        """Add a consumer (listening tap, spectrum) to the running fan-out. The list is replaced, never
        mutated, so the reader thread keeps iterating a consistent copy."""
        with self._feeds_lock:
            self.feeds = self.feeds + [feed]

    def detach(self, feed):
        with self._feeds_lock:
            self.feeds = [f for f in self.feeds if f is not feed]

    def _fan(self, data):
        self.last_data = time.time()
        for f in self.feeds:
            f.feed(data)

    def _read_loop(self):
        fd = self.proc.stdout.fileno()
        buf = b""
        while not self.stop_flag:
            try:
                data = os.read(fd, 65536)
            except OSError:
                return
            if not data:
                return
            buf += data
            n = len(buf) - len(buf) % CHUNK
            for i in range(0, n, CHUNK):
                self._fan(buf[i:i + CHUNK])
            buf = buf[n:]

    def _replay_loop(self):
        """Test source: feed a captured u8 IQ file at real time, looping."""
        per_sec = SAMPLE_RATE * 2
        while not self.stop_flag:
            with open(self.replay_file, "rb") as fh:
                t0, sent = time.time(), 0
                while not self.stop_flag:
                    data = fh.read(CHUNK)
                    if len(data) < CHUNK:
                        break
                    self._fan(data)
                    sent += CHUNK
                    ahead = sent / per_sec - (time.time() - t0)
                    if ahead > 0.02:
                        time.sleep(ahead)

    def alive(self):
        if self.replay_file:
            return self.thread is not None and self.thread.is_alive()
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        self.stop_flag = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except OSError:
                    pass
