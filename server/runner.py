import os
import re
import time
import subprocess
import threading
import logging
from collections import deque
from datetime import datetime
import json
import shutil

import calls
import talkgroups
import trunking
import rtl
from channelizer import (
    ChannelFeed, SdrSource, PlanError, plan_channels, missing_binaries, AUDIO_RATE, channel_enabled,
)

log = logging.getLogger("dsd-runner")

# A channel whose chain drops more IQ chunks than this each minute, for STALL_MINUTES minutes in a row after the
# first two minutes (start-up drops are normal), has fallen behind for good; the capture is restarted.
STALL_DROPS_PER_MIN = 1000
STALL_MINUTES = 2

DECODER_MODES = {
    "auto": {
        "label": "Auto (DMR/P25)",
        "flags": [],
        "file_token": "auto",
    },
    "legacy_auto": {
        "label": "Legacy Auto",
        "flags": ["-fa"],
        "file_token": "legacy_auto",
    },
    "dmr": {
        "label": "DMR",
        "flags": ["-fs"],
        "file_token": "dmr",
    },
    "dmr_inverted": {
        "label": "DMR Inverted",
        "flags": ["-fs", "-xr"],
        "file_token": "dmr_inv",
    },
    # Same DMR decoder (repeater BS + simplex MS/direct mode syncs) with the pinned/patched build from the
    # OpenWebRX DMR+ setup; the console marks direct-mode calls "| DM TS1/TS2". Own file token so DM channels are findable.
    "dmrplus": {
        "label": "DMR+ (repeater + direct mode)",
        "flags": ["-fs"],
        "file_token": "dmrplus",
    },
    "nxdn48": {
        "label": "NXDN48",
        "flags": ["-fi"],
        "file_token": "nxdn48",
    },
    "nxdn96": {
        "label": "NXDN96",
        "flags": ["-fn"],
        "file_token": "nxdn96",
    },
    "p25p1": {
        "label": "P25 Phase 1",
        "flags": ["-f1"],
        "file_token": "p25p1",
    },
    "p25p2": {
        "label": "P25 Phase 2",
        "flags": ["-f2"],
        "file_token": "p25p2",
    },
    "ysf": {
        "label": "YSF",
        "flags": ["-fy"],
        "file_token": "ysf",
    },
    "dpmr": {
        "label": "dPMR",
        "flags": ["-fm"],
        "file_token": "dpmr",
    },
    "dpmr_inverted": {
        "label": "dPMR Inverted",
        "flags": ["-fm", "-xd"],
        "file_token": "dpmr_inv",
    },
    "provoice": {
        "label": "ProVoice",
        "flags": ["-fp"],
        "file_token": "provoice",
    },
}

class LogBuffer:
    """Thread-safe log store with one bounded buffer per source: 'system' or a channel frequency
    (lines starting with '[446.0000M]'). A chatty channel can no longer evict everyone else's lines.
    Drop-in for the old deque: append(), iteration (balanced view) and len()."""

    _LABEL = re.compile(r"^\[(\d+(?:\.\d+)?[kMG]?)\]")

    def __init__(self, per_source=500):
        self._lock = threading.Lock()
        self._bufs = {"system": deque(maxlen=per_source)}
        self._per = per_source
        self._seq = 0

    def append(self, line):
        m = self._LABEL.match(line)
        key = m.group(1) if m else "system"
        with self._lock:
            self._seq += 1
            self._bufs.setdefault(key, deque(maxlen=self._per)).append((self._seq, line))

    def sources(self):
        with self._lock:
            keys = [k for k in self._bufs if k != "system"]
        def num(k):
            try:
                return float(k.rstrip("kMG"))
            except ValueError:
                return 0.0
        return ["system"] + sorted(keys, key=num)

    def snapshot(self, source=None, limit=300):
        """Lines in chronological order. One source: its last `limit` lines. All: a fair share per source
        (sources with fewer lines than their share give the surplus to the busier ones)."""
        limit = max(1, int(limit))
        with self._lock:
            if source and source != "all":
                items = list(self._bufs.get(source, ()))[-limit:]
            else:
                bufs = sorted(((k, list(b)) for k, b in self._bufs.items() if b), key=lambda kb: len(kb[1]))
                items, remaining = [], limit
                for i, (_, lines) in enumerate(bufs):
                    take = min(len(lines), remaining // (len(bufs) - i))
                    if take:
                        items.extend(lines[-take:])
                    remaining -= take
                items.sort(key=lambda t: t[0])
        return [line for _, line in items]

    def __iter__(self):
        return iter(self.snapshot())

    def __len__(self):
        with self._lock:
            return sum(len(b) for b in self._bufs.values())


class DSDRunner:
    def __init__(self, settings_file, root_dir):
        self.settings_file = settings_file
        self.root_dir = root_dir
        self.log_queue = LogBuffer()
        self.running = False
        self.dsd_process = None
        self.monitor_thread = None
        self.processing_thread = None
        self.kill_flag = False
        self.devices = []
        self.child_processes = []
        self._missing_dsd_logged = False
        self._processing_threads = []
        self._last_settings = {}
        self.status = {"mode": "starting", "channels": {}}
        self.on_recording = None        # callback(path) once a finished recording is in the archive
        self._live_wav = {}             # channel label -> WAV file dsd-fme is writing now
        self._live_calls = {}           # channel label -> per-call folder dsd-fme writes into (call mode)
        self._capture = (None, None)    # (SdrSource, center_hz) while multi-channel capture runs
        self.lists = talkgroups.Lists(os.path.join(root_dir, "talkgroups.json"))
        self._trunk_status = {}         # system name -> {"name", "protocol", "mode", "frequency", "device", "running"}
        self._trunk_error = None        # last invalid trunked_systems message, logged once

        self.log_queue.append("[system] DSDRunner initialized in memory.")

    def get_settings(self):
        """Read settings.json. The web server rewrites it in place, so a read can land mid-write:
        retry briefly, then fall back to the last good copy instead of reporting empty settings
        (which the watchdogs would mistake for a configuration change)."""
        err = None
        for _ in range(5):
            try:
                with open(self.settings_file, "r", encoding="utf-8") as f:
                    self._last_settings = json.load(f)
                return self._last_settings
            except json.JSONDecodeError as e:
                err = e
                time.sleep(0.05)
            except OSError as e:
                err = e
                break
        log.error(f"Failed to read settings file: {err}")
        return dict(self._last_settings)

    def current_wav(self, label):
        """Path of the recording being written for a channel label, or None."""
        call_dir = self._live_calls.get(label)
        if call_dir:
            return calls.newest_temp(call_dir)
        return self._live_wav.get(label)

    def live_labels(self):
        return sorted(set(self._live_wav) | set(self._live_calls))

    @staticmethod
    def call_mode(settings):
        """True when recordings are one file per call (recording_mode "calls"), False for time/size slices."""
        return str(settings.get("recording_mode", "slices")).strip().lower() == "calls"

    def capture(self):
        """(SdrSource, center_hz) of the running multi-channel capture, or (None, None)."""
        return self._capture

    def _decoder_mode(self, settings):
        mode = str(settings.get("decoder_mode", "auto")).strip().lower()
        if mode not in DECODER_MODES:
            self.log_queue.append(f"[warning] Unknown decoder_mode '{mode}', falling back to auto.")
            mode = "auto"
        return mode, DECODER_MODES[mode]

    def start(self):
        self.running = True
        self.kill_flag = False
        self.monitor_thread = threading.Thread(target=self._run_loop, daemon=True)
        self.monitor_thread.start()
        self.trunk_thread = threading.Thread(target=self._trunk_supervisor, daemon=True)
        self.trunk_thread.start()

    def stop(self):
        self.kill_flag = True
        self.running = False
        self._terminate_children()

    def _terminate_children(self):
        for proc in list(self.child_processes):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        for proc in list(self.child_processes):
            if proc and proc.poll() is None:
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self.child_processes = []

    def _reader_thread(self, stream, label=None):
        def _reader():
            try:
                for line in iter(stream.readline, ''):
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", errors="replace")
                    clean_line = line.strip()
                    if clean_line:
                        self.log_queue.append(f"[{label}] {clean_line}" if label else clean_line)
            except Exception as e:
                self.log_queue.append(f"[error] Log reader crashed: {e}")
                log.error(f"Reader crashed: {e}")
        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        return t

    def _start_dsd_fme(self, decoder, decoder_mode, rtl_input, wav_path_tmp):
        dsd_binary = shutil.which("dsd-fme")
        if not dsd_binary:
            if not self._missing_dsd_logged:
                self.log_queue.append("[error] dsd-fme binary not found in PATH. Install/build dsd-fme natively or run the Docker image.")
                self._missing_dsd_logged = True
            return None
        self._missing_dsd_logged = False

        dsd_cmd = [dsd_binary, *decoder["flags"], "-i", rtl_input, "-w", wav_path_tmp, "-N", "-o", "null"]
        stdbuf_binary = shutil.which("stdbuf")
        cmd = [stdbuf_binary, "-oL", *dsd_cmd] if stdbuf_binary else dsd_cmd
        self.log_queue.append("[system] Decoder backend: dsd_fme")
        self.log_queue.append(f"[system] Decoder mode: {decoder['label']} ({decoder_mode})")
        self.log_queue.append(f"> {' '.join(cmd)}")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            errors="replace",
            env={**os.environ.copy(), "TERM": "dumb"},
        )
        self.child_processes = [proc]
        self.dsd_process = proc
        self._reader_thread(proc.stdout)
        return proc

    def _discover_devices(self):
        """Connected RTL-SDR dongles with their serials, read through librtlsdr. Unlike running rtl_test, this
        does not open device 0, which another program (readsb, a second decoder) may be using."""
        devices = rtl.list_devices()
        if not devices:
            self.log_queue.append("[warning] No RTL-SDR found (or librtlsdr is missing).")
        self.devices = devices
        return devices

    def _run_loop(self):
        # Wait a sec for initial boot settings to populate if missing
        time.sleep(2)
        
        while self.running and not self.kill_flag:
            try:
                settings = self.get_settings()
                if settings.get("conventional_enabled") is False:
                    # Only trunked systems / scan lists run (each on its own dongle); nothing on device_index.
                    if self.status.get("mode") != "off":
                        self.log_queue.append("[system] Conventional channels are switched off.")
                    self.status = {"mode": "off", "channels": {}}
                    time.sleep(1)
                    continue

                # Multi-channel mode: runs until settings change or stop. If it cannot run
                # (bad config, csdr/rtl_sdr missing) we fall back to the classic single-channel
                # decoder on the first configured channel, so recording never stops.
                fallback = None
                channels = settings.get("channels")
                if channels:
                    if self._run_multi(settings) != "fallback":
                        continue
                    fallback = next((c for c in channels if isinstance(c, dict) and channel_enabled(c)), None)
                    self.log_queue.append("[system] Single-channel fallback active.")

                freq = (fallback or {}).get("frequency") or settings.get("frequency", "439.925M")
                gain = settings.get("gain", 42)
                ppm = settings.get("ppm", 0)
                bw = settings.get("bandwidth", 12)
                try:
                    idx = rtl.dsd_device(settings.get("device_index", 0))
                except (LookupError, ValueError) as e:
                    self.log_queue.append(f"[system] {e}; trying again in 30 s")
                    time.sleep(30)
                    continue
                sq = settings.get("squelch", 0)
                mode_settings = settings
                if fallback and fallback.get("decoder_mode"):
                    mode_settings = {**settings, "decoder_mode": fallback["decoder_mode"]}
                decoder_mode, decoder = self._decoder_mode(mode_settings)
                
                rtl_input = f"rtl:{idx}:{freq}:{gain}:{ppm}:{bw}:{sq}"
                
                if self.call_mode(settings):
                    self.log_queue.append("")
                    self.log_queue.append("--- STARTING NEW DECODER INSTANCE (one file per call) ---")
                    keep_going = self._settings_watch(settings)
                    if self._record_calls(freq, freq, decoder, decoder_mode, rtl_input, keep_going) == "crashed":
                        time.sleep(10)
                    continue

                start_ts = int(time.time())
                archive_dir = settings.get("archive_dir", os.path.join(self.root_dir, "voices"))
                os.makedirs(archive_dir, exist_ok=True)
                
                base_prefix = f"voice-{freq}-{decoder['file_token']}-48K"
                wav_file_tmp = f"{base_prefix}-{start_ts}.wav.tmp"
                wav_path_tmp = os.path.join(archive_dir, wav_file_tmp)
                
                self.log_queue.append(f"")
                self.log_queue.append(f"--- STARTING NEW DECODER INSTANCE ---")
                
                try:
                    self.dsd_process = self._start_dsd_fme(decoder, decoder_mode, rtl_input, wav_path_tmp)
                    if self.dsd_process is None:
                        time.sleep(10)
                        continue
                    self._live_wav[freq] = wav_path_tmp
                except FileNotFoundError:
                    self.log_queue.append("[error] Decoder binary not found! Are we running in Docker?")
                    time.sleep(10)
                    continue
                
                # Watchdog loop
                last_mtime = os.path.getmtime(self.settings_file) if os.path.exists(self.settings_file) else 0
                restart_reason = None
                
                while self.dsd_process.poll() is None and not self.kill_flag:
                    time.sleep(1)
                    
                    # Check settings
                    current_mtime = os.path.getmtime(self.settings_file) if os.path.exists(self.settings_file) else 0
                    if current_mtime != last_mtime:
                        new_s = self.get_settings()
                        if self._radio_changed(settings, new_s):
                            restart_reason = "Radio Settings Changed"
                            break
                        # File rotation limits apply live, without restarting the decoder.
                        settings = {**settings, **{k: new_s[k] for k in ("file_size_limit_mb", "file_max_age_minutes")
                                                    if k in new_s}}
                        last_mtime = current_mtime
                        
                    # Check Configurable File Size Limit
                    max_file_size_mb = float(settings.get("file_size_limit_mb", 5.0))
                    if os.path.exists(wav_path_tmp):
                        size_mb = os.path.getsize(wav_path_tmp) / (1024 * 1024)
                        if size_mb >= max_file_size_mb:
                            restart_reason = f"File chunk max size reached ({max_file_size_mb}MB)"
                            break

                    # Check Configurable Time Limit (so quiet channels still yield visible files)
                    max_file_age_min = float(settings.get("file_max_age_minutes", 15))
                    if max_file_age_min > 0 and time.time() - start_ts >= max_file_age_min * 60:
                        restart_reason = f"File chunk max age reached ({max_file_age_min} min)"
                        break
                            
                self._live_wav.pop(freq, None)
                # Wait for readers to clear
                if self.dsd_process and self.dsd_process.poll() is None:
                    self.log_queue.append(f"[system] Restarting decoder gracefully: {restart_reason}")
                    self._terminate_children()
                    
                # Validate output
                end_ts = int(time.time())
                duration = end_ts - start_ts
                
                wav_file_final = f"{base_prefix}-{start_ts}.wav"
                wav_path_final = os.path.join(archive_dir, wav_file_final)
                
                if os.path.exists(wav_path_tmp):
                    rc = self.dsd_process.returncode if self.dsd_process else None
                    crashed = (duration < 3 and restart_reason is None and rc not in (0, None))
                    if crashed:
                        # Crash loop: short run + non-zero exit — discard the fragment
                        os.remove(wav_path_tmp)
                    else:
                        os.rename(wav_path_tmp, wav_path_final)

                # Evaluate crash condition BEFORE async queue
                if duration < 3 and restart_reason is None and (self.dsd_process and self.dsd_process.returncode not in (0, None)):
                    self.log_queue.append(f"[error] dsd-fme crashed (exit {self.dsd_process.returncode}) after {duration}s. Sleeping 10s.")
                    time.sleep(10)
                    continue

                # Asynchronous compression & file rotation queue 
                if os.path.exists(wav_path_final) and os.path.getsize(wav_path_final) > 1024:
                    self.processing_thread = threading.Thread(
                        target=self._process_wav,
                        args=(wav_path_final, start_ts, end_ts, archive_dir, base_prefix),
                        daemon=True
                    )
                    self.processing_thread.start()
                elif os.path.exists(wav_path_final):
                    # Clean up empty wavs to prevent clutter
                    os.remove(wav_path_final)
                    
            except Exception as e:
                self.log_queue.append(f"[error] Runner loop crashed: {e}")
                log.error(f"Runner loop crashed: {e}")
                time.sleep(5)

    # Settings whose change restarts the decoder (single-channel mode).
    RADIO_KEYS = ("frequency", "gain", "ppm", "bandwidth", "device_index", "squelch", "channels", "decoder_mode",
                  "recording_mode", "conventional_enabled")

    @classmethod
    def _radio_changed(cls, old, new):
        return any(new.get(k) != old.get(k) for k in cls.RADIO_KEYS)

    def _settings_watch(self, settings):
        """keep_going() for single-channel call recording: False once stopping or radio settings changed."""
        state = {"mtime": os.path.getmtime(self.settings_file) if os.path.exists(self.settings_file) else 0}

        def keep_going():
            if self.kill_flag:
                return False
            mt = os.path.getmtime(self.settings_file) if os.path.exists(self.settings_file) else 0
            if mt != state["mtime"]:
                state["mtime"] = mt
                if self._radio_changed(settings, self.get_settings()):
                    self.log_queue.append("[system] Restarting decoder gracefully: Radio Settings Changed")
                    return False
            return True
        return keep_going

    # ── Per-call recording ────────────────────────────────────────────────────
    def _call_dir(self, label):
        return os.path.join(self.root_dir, "runtime", "calls", re.sub(r"[^\w.]", "_", label))

    def _record_calls(self, label, freq, decoder, decoder_mode, input_spec, keep_going, system=None):
        """Run one dsd-fme writing a WAV per call (-P) and an event log (-J) until keep_going() is False, archiving
        each call as it ends. Returns 'crashed' when the decoder died at once, else 'stopped'."""
        dsd_binary = shutil.which("dsd-fme")
        if not dsd_binary:
            if not self._missing_dsd_logged:
                self.log_queue.append("[error] dsd-fme binary not found in PATH. Install/build dsd-fme natively or run the Docker image.")
                self._missing_dsd_logged = True
            return "crashed"
        self._missing_dsd_logged = False
        call_dir = self._call_dir(label)
        os.makedirs(call_dir, exist_ok=True)
        events_path = os.path.join(call_dir, "events.log")
        events = calls.EventLog(events_path)
        self._collect_calls(call_dir, events, freq, decoder, system, leftovers=True)   # what a dead decoder left
        open(events_path, "w").close()
        cmd = [dsd_binary, *decoder["flags"], "-i", input_spec, "-7", call_dir, "-P", "-J", events_path,
               "-N", "-o", "null"]
        stdbuf = shutil.which("stdbuf")
        if stdbuf:
            cmd = [stdbuf, "-oL", *cmd]
        self.log_queue.append(f"[{label}] Decoder mode: {decoder['label']} ({decoder_mode}), one file per call")
        self.log_queue.append(f"[{label}] > {' '.join(cmd)}")
        started = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                    errors="replace", env={**os.environ, "TERM": "dumb"})
        except OSError as e:
            self.log_queue.append(f"[error] [{label}] cannot start dsd-fme: {e}")
            return "crashed"
        self.child_processes.append(proc)
        self._reader_thread(proc.stdout, label=label)
        self._live_calls[label] = call_dir
        try:
            while proc.poll() is None and keep_going():
                time.sleep(1)
                self._collect_calls(call_dir, events, freq, decoder, system)
        finally:
            self._live_calls.pop(label, None)
            if proc.poll() is None:
                proc.terminate()                 # dsd-fme closes and names the files of calls still open
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            self.child_processes = [p for p in self.child_processes if p is not proc]
            self._collect_calls(call_dir, events, freq, decoder, system, leftovers=True)
        if time.time() - started < 3 and proc.returncode not in (0, None) and keep_going():
            self.log_queue.append(f"[error] [{label}] dsd-fme crashed (exit {proc.returncode}). Sleeping 10s.")
            return "crashed"
        return "stopped"

    def _collect_calls(self, call_dir, events, freq, decoder, system=None, leftovers=False):
        """Archive every call file dsd-fme has finished. With leftovers, also the TEMP_ files of a decoder that is
        no longer running (they hold audio of calls it never closed, so they get no talkgroup or radio ID)."""
        events.poll()
        s = self.get_settings()
        archive_dir = s.get("archive_dir", os.path.join(self.root_dir, "voices"))
        try:
            names = sorted(os.listdir(call_dir))
        except OSError:
            return
        for name in names:
            path = os.path.join(call_dir, name)
            if name.startswith("TEMP_"):
                if not leftovers:
                    continue
                if os.path.getsize(path) <= calls.WAV_HEADER_BYTES:
                    os.remove(path)
                    continue
                info = {"time": int(os.path.getmtime(path)), "talkgroup": None, "source": None}
            elif name.endswith(".wav"):
                info = calls.parse_call_filename(name) or \
                    {"time": int(os.path.getmtime(path)), "talkgroup": None, "source": None}
            else:
                continue
            try:
                self._archive_call(path, info, events, freq, decoder, s, archive_dir, system)
            except OSError as e:
                self.log_queue.append(f"[error] [{freq}] could not archive call {name}: {e}")

    def _archive_call(self, path, info, events, freq, decoder, s, archive_dir, system=None):
        duration = calls.wav_seconds(path)
        try:
            min_s = float(s.get("min_call_seconds", 1.0) or 0)
        except (TypeError, ValueError):
            min_s = 1.0
        try:
            max_s = float(s.get("max_call_seconds", 0) or 0)
        except (TypeError, ValueError):
            max_s = 0.0
        event = events.claim(info["talkgroup"], info["source"], info["time"]) if info["talkgroup"] is not None else None
        freq = (event or {}).get("frequency") or freq    # the channel the call was on, when trunking or scanning
        end = info["time"] or int(time.time())
        start = end - duration
        meta = calls.call_metadata(info, event, freq, decoder["file_token"], start, end)
        if system:
            meta["system"] = system
        who = f"TG {meta['talkgroup']} from {meta['source']}" if meta["talkgroup"] is not None else "unknown call"
        if duration < min_s:
            os.remove(path)
            self.log_queue.append(f"[{freq}] Dropped a short call: {who} ({duration:.1f} s, minimum {min_s:g} s).")
            return
        if not self.lists.records(meta["talkgroup"], s.get("record_unknown_talkgroups", True)):
            os.remove(path)
            self.log_queue.append(f"[{freq}] Not recorded: {who} ({duration:.1f} s), talkgroup is set not to record.")
            return
        if meta["encrypted"] and not s.get("keep_encrypted_calls", True):
            os.remove(path)
            self.log_queue.append(f"[{freq}] Discarded encrypted call ({who}, {duration:.1f} s).")
            return
        os.makedirs(archive_dir, exist_ok=True)
        parts = calls.split_wav(path, max_s) if max_s > 0 else [(path, 0.0, duration)]
        tg_token = f"{calls.name_token(meta['talkgroup'])}_{calls.name_token(meta['source'])}"
        base_prefix = f"voice-{freq}-{decoder['file_token']}-8K"
        for i, (part, offset, secs) in enumerate(parts, 1):
            p_start = int(start + offset)
            p_end = int(round(start + offset + secs))
            p_meta = dict(meta, start=p_start, end=p_end, duration=round(secs, 2))
            if len(parts) > 1:
                p_meta["part"], p_meta["parts"] = i, len(parts)
            staged = os.path.join(archive_dir, f"{base_prefix}-{p_start}-{tg_token}-{i}.wav")
            shutil.move(part, staged)
            self.log_queue.append(f"[{freq}] Call {who}, {secs:.1f} s" + (f" (part {i}/{len(parts)})" if len(parts) > 1 else ""))
            self._submit_wav(staged, p_start, p_end, archive_dir, base_prefix, p_meta)

    # ── Trunked systems and scan lists ────────────────────────────────────────
    def _trunk_config(self):
        """(enabled systems, what forces a restart). Invalid settings run nothing and are logged once."""
        s = self.get_settings()
        try:
            systems = [x for x in trunking.clean_systems(s.get("trunked_systems") or []) if x["enabled"]]
        except trunking.TrunkError as e:
            systems = []
            if self._trunk_error != str(e):
                self.log_queue.append(f"[error] Trunked systems not started: {e}")
            self._trunk_error = str(e)
        else:
            self._trunk_error = None
        key = (json.dumps(systems, sort_keys=True), self.lists.version(), s.get("record_unknown_talkgroups", True))
        return systems, s.get("record_unknown_talkgroups", True), key

    def _trunk_supervisor(self):
        """Keeps one decoder thread per enabled system; restarts them all when the systems or talkgroups change."""
        running, key = [], None
        while not self.kill_flag:
            systems, record_unknown, new_key = self._trunk_config()
            if new_key != key:
                for stop_ev, t in running:
                    stop_ev.set()
                for stop_ev, t in running:
                    t.join(timeout=15)
                running, key = [], new_key
                self._trunk_status = {}
                for sysdef in systems:
                    stop_ev = threading.Event()
                    t = threading.Thread(target=self._trunk_loop, args=(sysdef, record_unknown, stop_ev), daemon=True)
                    t.start()
                    running.append((stop_ev, t))
            time.sleep(2)
        for stop_ev, t in running:
            stop_ev.set()
        for stop_ev, t in running:
            t.join(timeout=15)

    def _trunk_loop(self, sysdef, record_unknown, stop_ev):
        name = sysdef["name"]
        work = os.path.join(self.root_dir, "runtime", "trunk", re.sub(r"[^\w.]", "_", name))
        os.makedirs(work, exist_ok=True)
        map_path = group_path = None
        if sysdef["channel_map"]:
            map_path = os.path.join(work, "channel_map.csv")
            with open(map_path, "w") as f:
                f.write(trunking.channel_map_csv(sysdef))
        tgs = self.lists.items("talkgroups")
        if tgs:
            group_path = os.path.join(work, "group.csv")
            with open(group_path, "w") as f:
                f.write(trunking.group_csv(tgs))
        decoder = {"label": f"{trunking.PROTOCOLS[sysdef['protocol']]['label']} {sysdef['mode']}",
                   "flags": trunking.decoder_args(sysdef, map_path, group_path, not record_unknown),
                   "file_token": f"{sysdef['protocol']}_{sysdef['mode']}"}
        self._trunk_status[name] = {k: sysdef[k] for k in ("name", "protocol", "mode", "frequency", "device")}
        self._trunk_status[name]["running"] = True
        self.log_queue.append(f"[{name}] Starting {decoder['label']} on RTL-SDR {sysdef['device']}, {sysdef['frequency']}")
        keep_going = lambda: not stop_ev.is_set() and not self.kill_flag
        while keep_going():
            try:
                rtl_input = trunking.rtl_input(sysdef)
            except LookupError as e:
                self._trunk_status[name]["running"] = False
                self.log_queue.append(f"[{name}] {e}; trying again in 30 s")
                stop_ev.wait(30)
                self._trunk_status[name]["running"] = True
                continue
            if self._record_calls(f"trunk:{name}", sysdef["frequency"], decoder, sysdef["protocol"],
                                  rtl_input, keep_going, system=name) == "crashed":
                self._trunk_status[name]["running"] = False
                stop_ev.wait(10)
                self._trunk_status[name]["running"] = True
        self._trunk_status.pop(name, None)

    # ── Multi-channel mode ────────────────────────────────────────────────────
    def get_status(self):
        """Live capture state for the web UI: mode + per-channel health (enabled channels only)."""
        st = self.status
        out = {"mode": st.get("mode", "starting"), "center_hz": st.get("center_hz"), "channels": {},
               "trunked": [dict(v) for v in self._trunk_status.values()]}
        up = max(1.0, time.time() - st.get("since", time.time()))
        for freq, f in (st.get("channels") or {}).items():
            out["channels"][freq] = {
                "running": f.alive(),
                "realtime": round(f.audio_bytes / (AUDIO_RATE * 2 * up), 3),
                "dropped": f.dropped,
                "pipe_kb": f.pipe_size // 1024,
                "decoder_connected": f.client is not None,
                "level_db": f.level_db,
                "noise_db": f.noise_floor_db(),
                "gate_open": f.gate.open,
                "squelch_db": f.gate.threshold_db,
                "bandwidth_khz": f.ch.get("bandwidth_khz"),
            }
        return out

    def join_processing(self, timeout):
        """Wait (bounded) for in-flight MP3 encodes, legacy and multi-channel."""
        deadline = time.time() + timeout
        threads = list(self._processing_threads)
        if self.processing_thread:
            threads.append(self.processing_thread)
        for t in threads:
            t.join(timeout=max(0.1, deadline - time.time()))

    def _submit_wav(self, wav_path_final, start_ts, end_ts, archive_dir, base_prefix, call_meta=None):
        t = threading.Thread(target=self._process_wav,
                             args=(wav_path_final, start_ts, end_ts, archive_dir, base_prefix, call_meta), daemon=True)
        self._processing_threads = [x for x in self._processing_threads if x.is_alive()] + [t]
        t.start()

    @staticmethod
    def _behind(lag, drops, prev_drops, warm):
        """One minute's watchdog step: (new lag counts per channel, channels behind for STALL_MINUTES)."""
        new_lag = {}
        for freq, n in drops.items():
            heavy = warm and n - prev_drops.get(freq, n) > STALL_DROPS_PER_MIN
            new_lag[freq] = lag.get(freq, 0) + 1 if heavy else 0
        return new_lag, [freq for freq, k in new_lag.items() if k >= STALL_MINUTES]

    @staticmethod
    def _multi_cfg(s):
        """What forces a capture restart. squelch_db is excluded: it is applied live (see _apply_squelch)."""
        chans = [{k: v for k, v in c.items() if k != "squelch_db"} if isinstance(c, dict) else c
                 for c in (s.get("channels") or [])]
        return (chans, s.get("gain"), s.get("ppm"), s.get("device_index"), DSDRunner.call_mode(s),
                s.get("conventional_enabled"))

    def _apply_squelch(self, feeds, channels):
        """Push new squelch thresholds to the running channel feeds without restarting anything."""
        try:
            plan = plan_channels(channels, DECODER_MODES)
        except PlanError:
            return
        want = {c["freq"]: c["squelch_db"] for c in plan["channels"]}
        for f in feeds:
            if f.ch["freq"] in want and want[f.ch["freq"]] != f.ch.get("squelch_db"):
                f.set_squelch(want[f.ch["freq"]])
                self.log_queue.append(f"[system] Squelch for {f.ch['freq']} set to "
                                      f"{'off' if want[f.ch['freq']] is None else str(want[f.ch['freq']]) + ' dB'} (live)")

    def _run_multi(self, settings):
        """Run the shared SDR + per-channel chains/decoders. Returns 'changed' or 'fallback'."""
        try:
            plan = plan_channels(settings.get("channels"), DECODER_MODES)
        except PlanError as e:
            self.log_queue.append(f"[error] Invalid channels config: {e}")
            return "fallback"
        if not plan["channels"]:
            # Everything disabled: run nothing (no SDR, no decoders) until the config changes.
            self.log_queue.append("[system] All channels are disabled - capture idle (no SDR process running).")
            self.status = {"mode": "idle", "channels": {}}
            while not self.kill_flag:
                time.sleep(1)
                if self._multi_cfg(self.get_settings()) != self._multi_cfg(settings):
                    break
            return "changed"
        replay = os.environ.get("SDR_REPLAY_FILE")
        missing = missing_binaries() if not replay else []
        if missing:
            self.log_queue.append(f"[error] Multi-channel needs {', '.join(missing)} (not installed).")
            return "fallback"

        log_fn = self.log_queue.append
        while not self.kill_flag:
            feeds, workers, source = [], [], None
            stop_ev = threading.Event()
            try:
                log_fn(f"[system] Multi-channel: center {plan['center_hz'] / 1e6:.4f} MHz, "
                       + ", ".join(f"{c['freq']}({c['mode']})" for c in plan["channels"]))
                for ch in plan["channels"]:
                    f = ChannelFeed(ch, log_fn)
                    f.start()
                    feeds.append(f)
                source = SdrSource(plan, settings, feeds, log_fn, replay_file=replay)
                source.start()
                for ch in plan["channels"]:
                    t = threading.Thread(target=self._channel_loop, args=(ch, stop_ev), daemon=True)
                    t.start()
                    workers.append(t)
            except Exception as e:
                log_fn(f"[error] Multi-channel start failed: {e}")
                reason = "start failed"
                changed = False
            else:
                reason, changed = None, False
                last_mtime = os.path.getmtime(self.settings_file) if os.path.exists(self.settings_file) else 0
                started = time.time()
                self.status = {"mode": "multi", "center_hz": plan["center_hz"], "since": started,
                               "channels": {f.ch["freq"]: f for f in feeds}}
                self._capture = (source, plan["center_hz"])
                last_stat = started
                lag, prev_drops = {}, {f.ch["freq"]: 0 for f in feeds}
                while not self.kill_flag and reason is None:
                    time.sleep(1)
                    if not source.alive():
                        reason = "SDR source exited"
                    elif not all(f.alive() for f in feeds):
                        reason = "csdr chain died"
                    elif time.time() - max(source.last_data, started) > 15:
                        reason = "no IQ data for 15 s"
                    else:
                        mt = os.path.getmtime(self.settings_file) if os.path.exists(self.settings_file) else 0
                        if mt != last_mtime:
                            last_mtime = mt
                            new_s = self.get_settings()
                            if self._multi_cfg(new_s) != self._multi_cfg(settings):
                                reason, changed = "settings changed", True
                            else:
                                self._apply_squelch(feeds, new_s.get("channels"))
                    if time.time() - last_stat >= 60:
                        last_stat = time.time()
                        up = last_stat - started
                        stat = ", ".join(
                            f"{f.ch['freq']} audio={f.audio_bytes / (AUDIO_RATE * 2 * up):.3f}x-realtime dropped={f.dropped}"
                            for f in feeds)
                        log.info(f"chains: {stat}")
                        log_fn(f"[system] chains: {stat}")
                        drops = {f.ch["freq"]: f.dropped for f in feeds}
                        lag, stuck = self._behind(lag, drops, prev_drops, warm=up >= 120)
                        prev_drops = drops
                        if stuck:
                            reason = f"{', '.join(stuck)} kept dropping IQ for {STALL_MINUTES} min"
            # Teardown: decoders finalize their files first, then chains and SDR stop.
            self.status = {"mode": "restarting", "channels": {}}
            self._capture = (None, None)
            stop_ev.set()
            for t in workers:
                t.join(timeout=15)
            if source:
                source.stop()
            for f in feeds:
                f.stop()
            if self.kill_flag or changed:
                return "changed"
            log_fn(f"[error] Multi-channel stopped ({reason}); restarting in 10 s.")
            time.sleep(10)
            settings = self.get_settings()
            if not settings.get("channels"):
                return "changed"
            try:
                plan = plan_channels(settings.get("channels"), DECODER_MODES)
            except PlanError as e:
                log_fn(f"[error] Invalid channels config: {e}")
                return "fallback"
        return "changed"

    @staticmethod
    def _file_limits(s):
        try:
            mb = float(s.get("file_size_limit_mb", 5.0))
        except (TypeError, ValueError):
            mb = 5.0
        try:
            age = float(s.get("file_max_age_minutes", 15))
        except (TypeError, ValueError):
            age = 15.0
        return mb, age

    def _channel_loop(self, ch, stop_ev):
        """Per-channel recording loop: same rotation/finalize rules as the single-channel loop."""
        decoder = DECODER_MODES[ch["mode"]]
        label = ch["freq"]
        if self.call_mode(self.get_settings()):
            keep_going = lambda: not stop_ev.is_set() and not self.kill_flag
            while keep_going():
                if self._record_calls(label, ch["freq"], decoder, ch["mode"], f"tcp:127.0.0.1:{ch['port']}",
                                      keep_going) == "crashed":
                    stop_ev.wait(10)
            return
        dsd_binary = shutil.which("dsd-fme")
        if not dsd_binary:
            self.log_queue.append("[error] dsd-fme binary not found in PATH.")
            return
        while not stop_ev.is_set() and not self.kill_flag:
            s = self.get_settings()
            archive_dir = s.get("archive_dir", os.path.join(self.root_dir, "voices"))
            os.makedirs(archive_dir, exist_ok=True)
            start_ts = int(time.time())
            base_prefix = f"voice-{ch['freq']}-{decoder['file_token']}-48K"
            wav_tmp = os.path.join(archive_dir, f"{base_prefix}-{start_ts}.wav.tmp")
            cmd = [dsd_binary, *decoder["flags"], "-i", f"tcp:127.0.0.1:{ch['port']}",
                   "-w", wav_tmp, "-N", "-o", "null"]
            stdbuf = shutil.which("stdbuf")
            if stdbuf:
                cmd = [stdbuf, "-oL", *cmd]
            self.log_queue.append(f"[{label}] > {' '.join(cmd)}")
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                        bufsize=1, errors="replace", env={**os.environ, "TERM": "dumb"})
            except OSError as e:
                self.log_queue.append(f"[error] [{label}] cannot start dsd-fme: {e}")
                stop_ev.wait(10)
                continue
            self._reader_thread(proc.stdout, label=label)
            self._live_wav[label] = wav_tmp

            restart_reason = None
            max_mb, max_age = self._file_limits(s)
            last_cfg = time.time()
            while proc.poll() is None and not stop_ev.is_set() and not self.kill_flag:
                time.sleep(1)
                if time.time() - last_cfg >= 5:      # rotation limits apply live
                    last_cfg = time.time()
                    max_mb, max_age = self._file_limits(self.get_settings())
                if os.path.exists(wav_tmp) and os.path.getsize(wav_tmp) / (1024 * 1024) >= max_mb:
                    restart_reason = f"max size {max_mb}MB"
                    break
                if max_age > 0 and time.time() - start_ts >= max_age * 60:
                    restart_reason = f"max age {max_age} min"
                    break

            self._live_wav.pop(label, None)
            if proc.poll() is None:
                self.log_queue.append(f"[{label}] Finalizing recording: {restart_reason or 'stopping'}")
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            end_ts = int(time.time())
            duration = end_ts - start_ts
            crashed = restart_reason is None and not stop_ev.is_set() and duration < 3 \
                and proc.returncode not in (0, None)
            wav_final = wav_tmp[:-4]
            if os.path.exists(wav_tmp):
                if crashed:
                    os.remove(wav_tmp)
                else:
                    os.rename(wav_tmp, wav_final)
            if crashed:
                self.log_queue.append(f"[error] [{label}] dsd-fme crashed (exit {proc.returncode}) after {duration}s. Sleeping 10s.")
                stop_ev.wait(10)
                continue
            if os.path.exists(wav_final):
                if os.path.getsize(wav_final) > 1024:
                    self._submit_wav(wav_final, start_ts, end_ts, archive_dir, base_prefix)
                else:
                    os.remove(wav_final)

    def _process_wav(self, wav_path, start_ts, end_ts, archive_dir, base_prefix, call_meta=None):
        """Rotates the wav file and launches FFMPEG on it asynchronously. A call's metadata goes next to the
        archived file as <file>.call.json."""
        self.log_queue.append(f"[watcher] Submitting file for rotation processing: {wav_path}")
        date_dir = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
        full_date_dir = os.path.join(archive_dir, date_dir)
        os.makedirs(full_date_dir, exist_ok=True)
        
        base_name = f"{base_prefix}-{start_ts}-{end_ts}"
        if call_meta is not None:
            # Two slots of one channel can end calls in the same second: the talkgroup and radio ID keep names apart.
            base_name += f"-{calls.name_token(call_meta['talkgroup'])}_{calls.name_token(call_meta['source'])}"
            n, unique = 1, base_name
            while any(os.path.exists(os.path.join(full_date_dir, unique + ext)) for ext in (".wav", ".mp3")):
                n += 1
                unique = f"{base_name}_{n}"
            base_name = unique
        new_wav_path = os.path.join(full_date_dir, base_name + ".wav")
        new_mp3_path = os.path.join(full_date_dir, base_name + ".mp3")
        
        try:
            shutil.move(wav_path, new_wav_path)
            
            # FFMPEG compression natively via Python
            self.log_queue.append(f"[watcher] Encoding MP3... {base_name}.mp3")
            cmd = ["ffmpeg", "-nostdin", "-i", new_wav_path, "-vn", "-ar", "44100", "-ac", "2", "-b:a", "192k", new_mp3_path]
            
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode == 0 and os.path.exists(new_mp3_path):
                # Only delete original wav if compression was guaranteed identical
                os.remove(new_wav_path)
                self.log_queue.append(f"[watcher] Success! Purged original WAV.")
                try:
                    min_kb = float(self.get_settings().get("min_recording_kb", 0) or 0)
                except (TypeError, ValueError):
                    min_kb = 0
                if min_kb > 0 and os.path.getsize(new_mp3_path) < min_kb * 1024:
                    os.remove(new_mp3_path)
                    self.log_queue.append(f"[watcher] Discarded {base_name}.mp3 (under {min_kb:g} KB).")
                    return
                self._write_call_meta(new_mp3_path, call_meta)
                self._announce(new_mp3_path)
            else:
                self.log_queue.append(f"[watcher] Warning: FFMPEG failed (Code {result.returncode}), preserving .wav. {result.stderr}")
                self._write_call_meta(new_wav_path, call_meta)
                self._announce(new_wav_path)

        except FileNotFoundError:
             self.log_queue.append(f"[watcher] FFMPEG not installed on host. Preserving .wav file.")
             self._write_call_meta(new_wav_path, call_meta)
             self._announce(new_wav_path)
        except Exception as e:
             self.log_queue.append(f"[watcher] Error processing archive audio string: {e}")

    @staticmethod
    def _write_call_meta(path, call_meta):
        if call_meta is None:
            return
        with open(path + ".call.json.tmp", "w", encoding="utf-8") as f:
            json.dump(call_meta, f, indent=2)
        os.replace(path + ".call.json.tmp", path + ".call.json")

    def _announce(self, path):
        if self.on_recording and os.path.exists(path):
            try:
                self.on_recording(path)
            except Exception as e:
                log.error(f"Recording callback failed: {e}")
