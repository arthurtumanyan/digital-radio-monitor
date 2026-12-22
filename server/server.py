"""
Digital Radio Monitor – Web Server
REST API, server-sent events + file-based settings persistence (settings.json).
"""

import csv
import html
import http.server
import ipaddress
import queue
import select
import socket
import subprocess
import signal
import threading
import time
import json
import logging
import math
import os
import platform
import re
import urllib.parse
from collections import deque
from datetime import datetime, timezone

# ── Architecture detection ─────────────────────────────────────────────────────
_MACHINE = platform.machine().lower()
# faster-whisper's CTranslate2 and onnxruntime have 64-bit ARM (aarch64) builds but none for 32-bit ARM.
AI_AVAILABLE = not _MACHINE.startswith("arm")

# Local Imports
from runner import DSDRunner, DECODER_MODES
from channelizer import (plan_channels, PlanError, canonical_freq, channel_enabled, parse_squelch, parse_bandwidth,
                         DEFAULT_BANDWIDTH_KHZ, SAMPLE_RATE, SPECTRUM_BINS, TAP_RATE)
from live import LiveHub, VOICE_RATE
from live_stt import EngineTurns, LiveTranscriber
import stt
import events
import talkgroups
import alerts
import uploads
import mqtt
import trunking
import rtl
import retention
import stats
import access
import metrics
from events import EventBus

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("dsd-server")

# ── MongoDB Integration ────────────────────────────────────────────────────────
try:
    import pymongo
    MONGO_URL = os.environ.get("MONGO_URL")
    mongo_client = None
    mongo_col = None
except ImportError:
    mongo_client = None
    mongo_col = None
    MONGO_URL = None
    log.warning("pymongo not installed - NoSQL search disabled.")

def _init_mongo():
    global mongo_client, mongo_col
    if MONGO_URL and mongo_client is None:
        try:
            client = pymongo.MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
            db = client["dsd"]
            col = db["transcripts"]
            col.create_index([("transcript", pymongo.TEXT), ("filename", pymongo.TEXT)])
            col.create_index("filename", unique=True)
            col.create_index([("call.talkgroup", pymongo.ASCENDING), ("start", pymongo.DESCENDING)])
            mongo_client = client
            mongo_col = col
            log.info(f"MongoDB connected: {MONGO_URL}")
        except Exception as e:
            log.error(f"MongoDB connection failed: {e}")

def mongo_upsert(file_data: dict):
    if mongo_col is not None and "filename" in file_data:
        try:
            mongo_col.update_one(
                {"filename": file_data["filename"]},
                {"$set": file_data},
                upsert=True
            )
        except Exception as e:
            log.error(f"Mongo upsert failed: {e}")

def _sync_mongo():
    try:
        import time
        for _ in range(20):
            time.sleep(3)  # Wait for mongo container to spin up
            _init_mongo()
            if mongo_col is not None:
                break
        if mongo_col is None:
            return
        log.info("Syncing existing audio directory to MongoDB...")
        # Fetch filenames already indexed to avoid redundant upserts
        existing = set(
            d["filename"] for d in mongo_col.find({}, {"filename": 1, "_id": 0})
        )
        synced = 0
        for f in get_audio_files():
            if os.path.basename(f) not in existing:
                mongo_upsert(parse_filename(f))
                synced += 1
        log.info(f"MongoDB sync complete. {synced} new file(s) indexed.")
    except Exception as e:
        log.error(f"Uncaught exception in _sync_mongo thread: {e}")

# ── Script location (used for all relative paths) ──────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR   = _SCRIPT_DIR
JS_DIR       = os.path.join(STATIC_DIR, "js")
CSS_DIR      = os.path.join(STATIC_DIR, "css")
HTML_DIR     = os.path.join(STATIC_DIR, "html")

# Settings file lives in ROOT_DIR so it survives Docker volume mounts.
# Resolved after settings load.
ROOT_DIR     = os.environ.get("ROOT_DIR", "/mnt" if os.path.exists("/.dockerenv") else ".")
SETTINGS_FILE = os.path.join(ROOT_DIR, "settings.json")
lists = talkgroups.Lists(os.path.join(ROOT_DIR, "talkgroups.json"))

# ── Default settings (overridden by env vars at first boot, then by saved JSON) ─
_DEFAULT_SETTINGS = {
    # Server / web
    "page_size":   int(os.environ.get("PAGE_SIZE", 10)),
    # RTL-SDR / decoder
    "frequency":   os.environ.get("FREQ",      "446.2250M"),
    "gain":        float(os.environ.get("GAIN",  0)),
    "ppm":         int(os.environ.get("PPM",   0)),
    "bandwidth":   int(os.environ.get("BANDWIDTH", 12)),
    "squelch":     int(os.environ.get("SQUELCH_RMS", 0)),
    "device_index": rtl.clean_device(os.environ.get("INDEX", 0)),
    "decoder_mode": os.environ.get("DECODER_MODE", "auto"),
    # STT
    "stt_mode":    os.environ.get("STT_MODE", "budget"),  # budget | performance (Whisper only)
    "stt_language": os.environ.get("STT_LANGUAGE", "hy"),
    "stt_engine":  os.environ.get("STT_ENGINE", "auto"),  # auto | ohanasr | whisper
    "auto_transcribe": AI_AVAILABLE,
    "live_transcribe": False,     # transcribe what the channels hear while they record (CPU heavy)
    # Emergency
    "emergency_keywords": [
        kw.strip() for kw in
        os.environ.get("EMERGENCY_KEYWORDS", "").split(",") if kw.strip()
    ],
    "alert_webhook_url": os.environ.get("ALERT_WEBHOOK_URL", ""),
    "archive_dir": os.path.join(ROOT_DIR, "voices"),
    # Multi-channel capture: [] = classic single-channel mode (uses "frequency").
    # Items: {"frequency": "446.0000M", "decoder_mode": "dmr", "trim_hz": 0, "bandwidth_khz": 12, "squelch_db": -40}
    "channels": [],
    # Recordings smaller than this many KB are discarded after encoding (0 = keep everything).
    "min_recording_kb": 0,
    # "slices": a file per time/size slice of a channel; "calls": a file per call with its talkgroup and radio ID.
    "recording_mode": "slices",
    "min_call_seconds": 1.0,      # call mode: shorter calls are deleted
    "max_call_seconds": 0,        # call mode: longer calls are split into parts (0 = never)
    "keep_encrypted_calls": True,  # call mode: False deletes calls the decoder marks encrypted
    "record_unknown_talkgroups": True,  # call mode: False keeps only talkgroups listed in talkgroups.json
    # Alert rules by talkgroup, radio ID, tag, radio emergency, encryption and transcript words (see alerts.py).
    "alert_rules": [],
    # Call uploads (Rdio Scanner, OpenMHz, Broadcastify Calls) and MQTT; see uploads.py and mqtt.py.
    # Trunked systems and scan lists, each on an RTL-SDR of its own (see trunking.py); the conventional channels
    # (frequency / channels on device_index) can be switched off to leave every dongle to them.
    "trunked_systems": [],
    "conventional_enabled": True,
    # Archive retention: recordings older than this many days are deleted (0 = keep), then the oldest until the
    # archive is under retention_max_gb (0 = no limit). Checked every 10 minutes.
    "retention_days": 0,
    "retention_max_gb": 0,
    "uploads": [],
    "mqtt": {"enabled": False, "host": "", "port": 1883, "topic": "digital-radio-monitor", "username": "", "password": ""},
}

# ── Settings store (in-memory, mirrored to disk) ───────────────────────────────
_settings: dict = {}
_settings_lock  = threading.Lock()

def _load_settings():
    """Load settings from JSON file, falling back to defaults."""
    global _settings
    try:
        os.makedirs(ROOT_DIR, exist_ok=True)
        if os.path.isfile(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            merged = {**_DEFAULT_SETTINGS, **saved}
            _settings = merged
            log.info(f"Settings loaded from {SETTINGS_FILE}")
        else:
            _settings = dict(_DEFAULT_SETTINGS)
            _save_settings()
            log.info("No settings file found; defaults saved.")
    except Exception as e:
        log.error(f"Could not load settings: {e} — using defaults")
        _settings = dict(_DEFAULT_SETTINGS)
    # On 32-bit ARM, always override auto_transcribe regardless of what was saved on disk
    if not AI_AVAILABLE:
        _settings["auto_transcribe"] = False
        _settings["live_transcribe"] = False

def _save_settings():
    """Write current settings to JSON file."""
    try:
        os.makedirs(ROOT_DIR, exist_ok=True)
        data = json.dumps(_settings, ensure_ascii=False, indent=2)   # serialize first: keeps the truncate->write window tiny
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            f.write(data)
    except Exception as e:
        log.error(f"Could not save settings: {e}")

def get_setting(key, default=None):
    with _settings_lock:
        return _settings.get(key, default if default is not None else _DEFAULT_SETTINGS.get(key))

# ── Allowlist of settings keys accepted from the API ──────────────────────────
_ALLOWED_SETTINGS_KEYS = {
    "page_size", "frequency", "gain", "ppm", "bandwidth", "squelch",
    "device_index", "decoder_mode", "stt_mode", "stt_language", "stt_engine", "auto_transcribe",
    "live_transcribe",
    "emergency_keywords", "alert_webhook_url", "archive_dir", "file_size_limit_mb", "file_max_age_minutes",
    "channels", "min_recording_kb", "recording_mode", "min_call_seconds", "max_call_seconds", "keep_encrypted_calls",
    "record_unknown_talkgroups", "alert_rules", "uploads", "mqtt",
    "trunked_systems", "conventional_enabled", "retention_days", "retention_max_gb",
}
RECORDING_MODES = ("slices", "calls")

def normalize_channels(channels: list) -> list:
    """Canonical stored form: only known keys; trim_hz omitted when 0 and enabled omitted when true."""
    out = []
    for ch in channels:
        item = {"frequency": canonical_freq(ch["frequency"]),
                "decoder_mode": str(ch.get("decoder_mode", "dmr")).strip().lower()}
        trim = int(ch.get("trim_hz", 0) or 0)
        if trim:
            item["trim_hz"] = trim
        if not channel_enabled(ch):
            item["enabled"] = False
        bw = parse_bandwidth(ch.get("bandwidth_khz"), item["frequency"])
        if bw != DEFAULT_BANDWIDTH_KHZ:
            item["bandwidth_khz"] = bw
        sq = parse_squelch(ch.get("squelch_db"), item["frequency"])
        if sq is not None:
            item["squelch_db"] = sq
        out.append(item)
    return out

def clean_uploads(value) -> list:
    """Validated upload targets; a masked key keeps the stored key of the target with the same id."""
    if not isinstance(value, list):
        raise uploads.TargetError("uploads must be a list")
    previous = {t.get("id"): t for t in _settings.get("uploads", []) or [] if isinstance(t, dict)}
    return [uploads.clean_target(t, previous) for t in value]


def conventional_device(s: dict):
    """The dongle the conventional channels use, or None when they are switched off."""
    return s.get("device_index", 0) if s.get("conventional_enabled", True) is not False else None


def public_settings() -> dict:
    """Settings as the API shows them: API keys and the MQTT password are masked."""
    with _settings_lock:
        snap = dict(_settings)
    snap["uploads"] = uploads.masked(snap.get("uploads"))
    m = dict(snap.get("mqtt") or {})
    if m.get("password"):
        m["password"] = uploads.MASK
    snap["mqtt"] = m
    return snap


def update_settings(partial: dict):
    """Merge partial dict into settings and persist. Unknown keys are rejected."""
    with _settings_lock:
        # Type-cast numeric fields
        int_fields = {"page_size", "ppm", "bandwidth", "squelch"}
        float_fields = {"gain", "file_size_limit_mb", "file_max_age_minutes", "min_recording_kb",
                        "min_call_seconds", "max_call_seconds", "retention_days", "retention_max_gb"}
        bool_fields = {"auto_transcribe", "live_transcribe", "keep_encrypted_calls", "record_unknown_talkgroups",
                       "conventional_enabled"}
        for k, v in partial.items():
            if k not in _ALLOWED_SETTINGS_KEYS:
                log.warning(f"Ignoring unknown settings key: {k!r}")
                continue
            if k in int_fields:
                try:
                    _settings[k] = int(v)
                except (ValueError, TypeError):
                    pass
            elif k in float_fields:
                try:
                    _settings[k] = float(v)
                except (ValueError, TypeError):
                    pass
            elif k in bool_fields:
                _settings[k] = bool(v)
            elif k == "device_index":
                _settings[k] = rtl.clean_device(v)     # checked in the POST handler; an index or a serial
            elif k == "channels":
                if v in ([], None):
                    _settings[k] = []
                else:
                    try:
                        plan_channels(v, DECODER_MODES)
                        _settings[k] = normalize_channels(v)
                    except PlanError as e:
                        log.warning(f"Rejected invalid channels setting: {e}")
            elif k == "emergency_keywords" and isinstance(v, list):
                _settings[k] = [str(kw).strip() for kw in v if str(kw).strip()]
            elif k == "trunked_systems":
                try:
                    _settings[k] = trunking.clean_systems(v, conventional_device({**_settings, **partial}))
                except trunking.TrunkError as e:
                    log.warning(f"Rejected trunked systems: {e}")
            elif k == "uploads":
                try:
                    _settings[k] = clean_uploads(v)
                except uploads.TargetError as e:
                    log.warning(f"Rejected upload targets: {e}")
            elif k == "mqtt":
                try:
                    _settings[k] = mqtt.clean_config(v, _settings.get("mqtt"), uploads.MASK)
                except ValueError as e:
                    log.warning(f"Rejected MQTT settings: {e}")
            elif k == "alert_rules":
                if isinstance(v, list):
                    try:
                        _settings[k] = [alerts.clean_rule(r) for r in v]
                    except alerts.RuleError as e:
                        log.warning(f"Rejected alert rules: {e}")
            elif k == "recording_mode":
                mode = str(v).strip().lower()
                if mode in RECORDING_MODES:
                    _settings[k] = mode
                else:
                    log.warning(f"Ignoring unknown recording mode: {mode!r}")
            elif k == "stt_engine":
                engine = str(v).strip()
                if engine == "auto" or engine in stt.ENGINE_NAMES:
                    _settings[k] = engine
                else:
                    log.warning(f"Ignoring unknown STT engine: {engine!r}")
            elif k == "stt_language":
                language = str(v).strip().lower()
                if re.fullmatch(r"[a-z]{2,3}", language):
                    _settings[k] = language
                else:
                    log.warning(f"Ignoring invalid STT language code: {language!r}")
            elif k in ["archive_dir", "alert_webhook_url", "frequency", "stt_mode", "decoder_mode"]:
                _settings[k] = str(v).strip()
        _save_settings()
    # Reload the STT engine if anything that selects it changed
    if {"stt_mode", "stt_language", "stt_engine"} & partial.keys():
        _reload_stt_engine()

# ── STT engine ────────────────────────────────────────────────────────────────
_stt_engine = None
_stt_lock   = threading.Lock()

def _reload_stt_engine():
    """Drop the cached engine so the next transcription request reloads it."""
    global _stt_engine
    with _stt_lock:
        _stt_engine = None
    log.info("STT engine cache cleared — will reload on next transcription.")

def get_stt_engine():
    global _stt_engine
    if not AI_AVAILABLE:
        return None
    with _stt_lock:
        # Double-checked locking — only one thread loads the model.
        if _stt_engine is not None:
            return _stt_engine
        language = get_setting("stt_language", "hy")
        engine   = get_setting("stt_engine", "auto")
        try:
            _stt_engine = stt.load_engine(language, engine, get_setting("stt_mode", "budget"))
            log.info(f"STT engine loaded: {_stt_engine.name} for {language!r}")
        except stt.EngineUnavailable as e:
            log.warning(f"STT disabled, no engine for {language!r} ({engine}): {e}")
            _stt_engine = None
        except Exception as e:
            log.error(f"STT engine load error: {e}")
            _stt_engine = None
    return _stt_engine

# ── Live events (SSE) ─────────────────────────────────────────────────────────
bus = EventBus()

# ── Alert store ───────────────────────────────────────────────────────────────
_alerts: deque = deque(maxlen=100)
_alerts_lock   = threading.Lock()

_active_transcriptions = set()
_active_transcriptions_lock = threading.Lock()

def record_alert(file_url: str, text: str, keywords: list, rule: dict = None, call: dict = None):
    """Store and broadcast an alert, and send it to the webhook. Without a rule it is an emergency keyword match
    in a transcript; with one, an alert rule that the call (and its transcript, for rules with words) met."""
    alert = {
        "file":      file_url,
        "text":      text[:500],
        "keywords":  keywords,
        "timestamp": datetime.now().isoformat(),
        "rule":      rule["name"] if rule else None,
        "tone":      rule["tone"] if rule else "siren",
        "call":      call,
    }
    with _alerts_lock:
        _alerts.appendleft(alert)
    counters.inc("drm_alerts_total", {"rule": rule["name"] if rule else "keyword"})
    bus.publish("alert", alert)
    mqtt_pub.send("alert", alert)
    if rule:
        log.warning(f"Alert rule '{rule['name']}' matched {file_url}" + (f": {keywords}" if keywords else ""))
        if rule["webhook"]:
            notify_webhook({"event": "rule", **alert})
    else:
        log.warning(f"EMERGENCY detected in {file_url}: {keywords}")
        notify_webhook({"event": "recording", **alert})


def alert_rules() -> list:
    """Rules from settings; a rule edited by hand into something invalid is skipped (and logged) instead of
    breaking every alert."""
    out = []
    for raw in get_setting("alert_rules", []) or []:
        try:
            out.append(alerts.clean_rule(raw))
        except alerts.RuleError as e:
            log.warning(f"Skipping alert rule: {e}")
    return out


def call_summary(call: dict) -> str:
    """One line for a call alert: talkgroup and radio with their names, flags and length."""
    tg = f"TG {call.get('talkgroup')}" + (f" {call['talkgroup_alias']}" if call.get("talkgroup_alias") else "")
    src = str(call.get("source")) + (f" ({call['source_alias']})" if call.get("source_alias") else "")
    flags = [f for f, on in (("radio emergency", call.get("emergency")), ("encrypted", call.get("encrypted"))) if on]
    return f"{tg} from {src}" + (f", {', '.join(flags)}" if flags else "") + f", {call.get('duration', 0)} s"

def post_webhook(payload: dict, url: str = None, timeout: float = 5):
    """POST `payload` as JSON to the alert webhook. Returns (ok, http_status or None, error text or None)."""
    import socket as so
    import urllib.request as ur
    import urllib.error as ue
    url = (url if url is not None else get_setting("alert_webhook_url", "")).strip()
    if not url:
        return False, None, "no webhook URL is set"
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return False, None, "the webhook URL must start with http:// or https://"
    req = ur.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json", "User-Agent": "digital-radio-monitor"}, method="POST")
    class NoRedirect(ur.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None                     # a redirect is reported as an HTTP 3xx, never followed
    try:
        with ur.build_opener(NoRedirect).open(req, timeout=timeout) as r:
            return True, r.status, None
    except ue.HTTPError as e:
        return False, e.code, f"HTTP {e.code}"
    except Exception as e:
        # Deliberately coarse: the reason (refused, unreachable, DNS) is logged, not returned, so this cannot be
        # used to probe which hosts and ports exist on the network.
        log.info(f"Webhook to {url} failed: {getattr(e, 'reason', e)}")
        timed_out = isinstance(getattr(e, "reason", e), (so.timeout, TimeoutError))
        return False, None, "the receiver did not answer in time" if timed_out else "could not connect to the receiver"

def notify_webhook(payload: dict):
    """Send an alert to the webhook in the background, so a slow receiver never holds up transcription."""
    if not get_setting("alert_webhook_url", ""):
        return
    def send():
        ok, status, err = post_webhook(payload)
        if ok:
            log.info(f"Webhook delivered ({status}): {payload.get('event')} {payload.get('keywords')}")
        else:
            log.error(f"Webhook failed: {err}")
    threading.Thread(target=send, daemon=True).start()

def scan_for_emergency(text: str) -> list:
    keywords = get_setting("emergency_keywords", [])
    lower = text.lower()
    return [kw for kw in keywords if kw.lower() in lower]

# ── Audio / filesystem helpers ─────────────────────────────────────────────────
AUDIO_EXTENSIONS = {".wav", ".mp3"}
IMAGE_EXTENSIONS = {".ico", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp"}

# Host names the web UI may be reached by, besides IP addresses and localhost (comma-separated, e.g. "pi.lan,radio.example").
ALLOWED_HOSTS = {h.strip().lower().rstrip(".") for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}

REFUSED_HOSTS_LOGGED = 50       # bounded: a flood of made-up names cannot grow memory or the log
_refused_hosts = set()
_refused_hosts_lock = threading.Lock()

def host_allowed(host_header) -> bool:
    """DNS rebinding defence. A page on another site can point its own name at this server; the browser then sends
    that name as Host (and as Origin), so same-origin checks pass and it could read and change everything here.
    Only a bare IP address, localhost or a name in ALLOWED_HOSTS is served. A missing Host (not a browser) passes."""
    if not host_header:
        return True
    host = host_header.strip().lower()
    if host.startswith("["):                               # [IPv6]:port
        host = host[1:host.find("]")] if "]" in host else host
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    host = host.rstrip(".")
    if host == "localhost" or host in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False

def safe_join(base: str, rel: str):
    """Join `rel` under `base`; None if the result escapes it (e.g. '../server.py')."""
    base = os.path.abspath(base)
    full = os.path.abspath(os.path.join(base, rel))
    return full if full == base or full.startswith(base + os.sep) else None

def audio_dir() -> str:
    return get_setting("archive_dir", os.path.join(ROOT_DIR, "voices"))

def is_under_audio_dir(abs_path: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(abs_path), os.path.abspath(audio_dir())]) == os.path.abspath(audio_dir())
    except ValueError:
        return False

def get_audio_files() -> list:
    d = audio_dir()
    if not os.path.isdir(d):
        return []
    files = []
    for root, _, filenames in os.walk(d):
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in AUDIO_EXTENSIONS:
                files.append(os.path.join(root, fn))
                
    def safe_mtime(f):
        try:
            return os.path.getmtime(f)
        except OSError:
            return 0
            
    files.sort(key=safe_mtime, reverse=True)
    return files

def parse_filename(abs_path: str) -> dict:
    fn    = os.path.basename(abs_path)
    stem  = os.path.splitext(fn)[0]
    parts = stem.split("-")

    def safe(lst, i, d=""): return lst[i] if i < len(lst) else d

    def ts_iso(raw):
        try:    return datetime.fromtimestamp(int(raw)).isoformat()
        except: return ""

    rel_url = "/" + os.path.relpath(abs_path, "/")
    size_kb = 0
    try:    size_kb = round(os.path.getsize(abs_path) / 1024, 1)
    except: pass

    transcript = None
    alerts_cached = []
    tp = abs_path + ".transcript.json"
    if os.path.isfile(tp):
        try:
            with open(tp) as f:
                td = json.load(f)
            transcript    = td.get("text")
            alerts_cached = td.get("alerts", [])
        except (OSError, json.JSONDecodeError) as e:
            log.debug(f"Could not read transcript for {abs_path}: {e}")

    call = None
    cp = abs_path + ".call.json"
    if os.path.isfile(cp):
        try:
            with open(cp) as f:
                call = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            log.debug(f"Could not read call metadata for {abs_path}: {e}")

    with _active_transcriptions_lock:
        is_transcribing = abs_path in _active_transcriptions

    return {
        "url":             rel_url,
        "filename":        fn,
        "frequency":       safe(parts, 1),
        "modulation":      safe(parts, 2),
        "sample_rate":     safe(parts, 3),
        "start":           ts_iso(safe(parts, 4)),
        "end":             ts_iso(safe(parts, 5)),
        "size_kb":         size_kb,
        "transcript":      transcript,
        "alerts":          alerts_cached,
        "emergency":       bool(alerts_cached),
        "is_transcribing": is_transcribing,
        "is_transcribed":  os.path.isfile(tp),
        "call":            lists.annotate(call),
    }


def call_filters(qs) -> dict:
    """Call metadata filters of /api/audio_files: talkgroup, source, encrypted=1, call_emergency=1.
    Keys are fields of a recording's `call`; numeric IDs compare as numbers, like the sidecar stores them."""
    filters = {}
    for key in ("talkgroup", "source"):
        v = qs.get(key, [""])[0].strip()
        if v:
            filters[key] = int(v) if v.isdigit() else v
    for key, param in (("encrypted", "encrypted"), ("emergency", "call_emergency")):
        if qs.get(param, [""])[0] in ("1", "true"):
            filters[key] = True
    return filters


def call_matches(item: dict, filters: dict) -> bool:
    call = item.get("call") or {}
    return all(call.get(k) == v for k, v in filters.items())

# ── Transcription ──────────────────────────────────────────────────────────────
_engine_turns = EngineTurns()

def transcribe_file(abs_path: str) -> dict:
    with _engine_turns.turn():
        engine = get_stt_engine()
        if engine is None:
            return {"error": "STT not available (no engine could be loaded, see server log)", "code": 501}
        if not os.path.isfile(abs_path):
            return {"error": "File not found", "code": 404}
        url = "/" + os.path.relpath(abs_path, "/")
        try:
            log.info(f"Transcribing: {abs_path}")
            bus.publish("transcribing", {"url": url})
            t        = engine.transcribe(abs_path)
            text     = t.text
            duration = t.duration
            found    = scan_for_emergency(text)
            result   = {"text": text, "language": t.language, "duration": duration,
                        "engine": t.engine, "alerts": found, "emergency": bool(found),
                        "segments": [{"start": a, "end": b, "text": x} for a, b, x in t.segments]}
            tp = abs_path + ".transcript.json"
            try:
                with open(tp, "w") as f:
                    json.dump(result, f, ensure_ascii=False, indent=2)
            except OSError: pass
            if result["emergency"]:
                record_alert(url, text, found)
            call = parse_filename(abs_path)["call"]
            for rule, words in alerts.rules_for_transcript(alert_rules(), call, text):
                record_alert(url, text, words, rule=rule, call=call)
            bus.publish("transcript", {"url": url, "text": text, "alerts": found, "emergency": bool(found)})
            log.info(f"Done ({duration}s): {text[:80]}")
            threading.Thread(target=mongo_upsert, args=(parse_filename(abs_path),), daemon=True).start()
            return result
        except Exception as e:
            log.error(f"Transcription error: {e}")
            bus.publish("transcript", {"url": url, "error": str(e)})
            return {"error": str(e), "code": 500}

def status_snapshot() -> dict:
    """Per-channel configuration + live state, for the dashboard and the PWA."""
    live = process_runner.get_status() if process_runner else {"mode": "starting", "channels": {}}
    chans = []
    for ch in (get_setting("channels", []) or []):
        if not isinstance(ch, dict) or not ch.get("frequency"):
            continue
        freq = canonical_freq(ch["frequency"])
        enabled = channel_enabled(ch)
        item = {"frequency": freq, "decoder_mode": ch.get("decoder_mode", "dmr"), "enabled": enabled,
                "state": "disabled" if not enabled else "starting"}
        st = live["channels"].get(freq)
        if enabled and st:
            item.update(st)
            item["state"] = "running" if st["running"] else "stopped"
        chans.append(item)
    mode = live["mode"] if chans or live["mode"] == "off" else "single"
    return {"mode": mode, "center_hz": live.get("center_hz"), "channels": chans,
            "frequency": get_setting("frequency"), "decoder_mode": get_setting("decoder_mode"),
            "live": process_runner.live_labels() if process_runner else [],
            "span_hz": SAMPLE_RATE if live.get("center_hz") else None,
            "taps": live_hub.tap_list() if live_hub else [],
            "live_stt": live_stt_enabled(), "ai_available": AI_AVAILABLE,
            "trunked": live.get("trunked", []), "conventional": get_setting("conventional_enabled", True) is not False}


def apply_retention() -> int:
    """Delete what the retention settings say to; returns how many recordings went."""
    try:
        days = max(0.0, float(get_setting("retention_days", 0) or 0))
        max_gb = max(0.0, float(get_setting("retention_max_gb", 0) or 0))
    except (TypeError, ValueError):
        return 0
    if not days and not max_gb:
        return 0
    files = []
    for path in get_audio_files():
        try:
            st = os.stat(path)
        except OSError:
            continue
        side = sum(os.path.getsize(path + x) for x in retention.SIDECARS if os.path.exists(path + x))
        files.append((path, st.st_mtime, st.st_size + side))
    doomed = retention.plan(files, time.time(), days, int(max_gb * 1024 ** 3))
    if not doomed:
        return 0
    freed = sum(retention.delete(p, audio_dir()) for p in doomed)
    if mongo_col is not None:
        try:
            mongo_col.delete_many({"filename": {"$in": [os.path.basename(p) for p in doomed]}})
        except Exception as e:
            log.error(f"Retention: MongoDB cleanup failed: {e}")
    msg = f"Retention: deleted {len(doomed)} recordings ({freed / 1024 ** 2:.1f} MB)"
    log.info(msg)
    if process_runner:
        process_runner.log_queue.append(f"[system] {msg}")
    return len(doomed)


def _retention_worker():
    time.sleep(60)
    while True:
        try:
            apply_retention()
        except Exception as e:
            log.error(f"Retention failed: {e}")
        time.sleep(600)


def _status_broadcaster():
    """Status every 2 s; listening taps (signal level for the squelch) every 0.5 s while any is open."""
    import time
    tick = 0
    while True:
        time.sleep(0.5)
        tick += 1
        if tick % 60 == 0:                               # every 30 s, retained, for MQTT dashboards
            try:
                mqtt_pub.send("status", status_snapshot(), retain=True)
            except Exception as e:
                log.error(f"MQTT status failed: {e}")
        if not bus.has_subscribers():
            continue
        try:
            if tick % 4 == 0:
                bus.publish("status", status_snapshot())
            elif live_hub and live_hub.taps:
                bus.publish("taps", live_hub.tap_list())
        except Exception as e:
            log.error(f"Status broadcast failed: {e}")


def _log_integration(msg: str):
    """Upload and MQTT messages go to the server log and the Logs page."""
    log.info(msg)
    if process_runner:
        process_runner.log_queue.append(f"[upload] {msg}")


gate = access.Access()
counters = metrics.Counters()
STARTED = time.time()
uploader = uploads.Uploader(lambda: get_setting("uploads", []) or [], _log_integration)
mqtt_pub = mqtt.Publisher(lambda: get_setting("mqtt"), _log_integration)


def run_call_script(path: str):
    """CALL_SCRIPT (environment only, never set from the web UI): run after each finished call with the recording
    and its .call.json as arguments, like trunk-recorder's uploadScript."""
    script = os.environ.get("CALL_SCRIPT", "").strip()
    if not script:
        return
    def run():
        try:
            r = subprocess.run([script, path, path + ".call.json"], capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                _log_integration(f"CALL_SCRIPT exited {r.returncode} for {os.path.basename(path)}: {r.stderr.strip()[:300]}")
        except (OSError, subprocess.TimeoutExpired) as e:
            _log_integration(f"CALL_SCRIPT failed for {os.path.basename(path)}: {e}")
    threading.Thread(target=run, daemon=True).start()


def _on_recording(path):
    info = parse_filename(path)
    bus.publish("recording", info)
    threading.Thread(target=mongo_upsert, args=(info,), daemon=True).start()
    counters.inc("drm_recordings_total")
    if info["call"]:
        system = {"system": info["call"].get("system") or "conventional"}
        counters.inc("drm_calls_total", system)
        counters.inc("drm_call_seconds_total", system, info["call"].get("duration") or 0)
        for rule in alerts.rules_for_call(alert_rules(), info["call"]):
            record_alert(info["url"], call_summary(info["call"]), [], rule=rule, call=info["call"])
        uploader.submit(path, info["call"])
        mqtt_pub.send("call", {"file": info["url"], "frequency": info["frequency"], **info["call"]})
        run_call_script(path)

# ── Live transcription ────────────────────────────────────────────────────────
_live_texts: deque = deque(maxlen=50)
_live_texts_lock = threading.Lock()

def live_stt_enabled() -> bool:
    return AI_AVAILABLE and bool(get_setting("live_transcribe", False))

def transcribe_live(path: str):
    """One utterance heard on a channel; it goes before recordings waiting for the engine."""
    engine = get_stt_engine()
    if engine is None:
        return None
    with _engine_turns.turn(live=True):
        return engine.transcribe(path)

def _on_live_transcript(label, utterance, t):
    found = scan_for_emergency(t.text)
    item = {"channel": label, "time": datetime.fromtimestamp(utterance.start, timezone.utc).isoformat(),
            "duration": round(utterance.seconds, 1), "text": t.text.strip(), "keywords": found, "emergency": bool(found)}
    with _live_texts_lock:
        _live_texts.appendleft(item)
    bus.publish("live_transcript", item)
    if found:
        log.warning(f"EMERGENCY heard live on {label}: {found}")

# ── HTTP handler ───────────────────────────────────────────────────────────────
class Server(http.server.SimpleHTTPRequestHandler):

    def log_message(self, fmt, *args):
        log.debug(f"{self.address_string()} – {fmt % args}")

    def _api_fs_get(self, qs):
        """Returns directory listing for the UI folder picker."""
        try:
            target_dir = qs.get("path", [ROOT_DIR])[0]
            target_dir = os.path.abspath(target_dir).replace('\\', '/')
            if not os.path.isdir(target_dir):
                return self._json(404, {"error": "Directory not found"})

            # Security: only allow browsing inside ROOT_DIR
            root_abs = os.path.abspath(ROOT_DIR)
            try:
                common = os.path.commonpath([target_dir, root_abs])
            except ValueError:
                common = None
            if common != root_abs:
                return self._json(403, {"error": "Access denied: path is outside the allowed root"})

            dirs = []
            for entry in os.scandir(target_dir):
                if entry.is_dir() and not entry.name.startswith('.'):
                    dirs.append({
                        "name": entry.name,
                        "path": entry.path.replace('\\', '/')
                    })
            
            dirs.sort(key=lambda x: x["name"].lower())
            
            parent_dir = os.path.dirname(target_dir).replace('\\', '/')
            if parent_dir == target_dir or target_dir == root_abs or target_dir == "/":
                parent_dir = ""

            self._json(200, {
                "current_dir": target_dir,
                "parent_dir": parent_dir,
                "directories": dirs
            })
        except Exception as e:
            self._json(500, {"error": str(e)})

    def _api_sdr_devices(self):
        # Scan devices dynamically and return
        global process_runner
        devices = process_runner._discover_devices() if process_runner else []
        self._json(200, devices)

    def _api_logs(self, qs):
        # Snapshot of the live decoder tail. ?channel=system|446.0000M|all (default all = fair share per source)
        global process_runner
        if not process_runner:
            self._json(200, []); return
        channel = qs.get("channel", ["all"])[0]
        try:
            limit = min(1000, max(10, int(qs.get("limit", ["300"])[0])))
        except ValueError:
            limit = 300
        self._json(200, process_runner.log_queue.snapshot(channel, limit))

    def _api_status(self):
        self._json(200, status_snapshot())

    def _api_events(self):
        """Server-sent events: status every 2 s, plus recording / transcript / alert pushes."""
        q = bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.write(events.format_event("status", status_snapshot()))
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = b": keepalive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            bus.unsubscribe(q)

    # ── Live listening ────────────────────────────────────────────────────────
    def _client_gone(self):
        """True once the browser has closed the connection (it sends nothing after the request)."""
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            return bool(r) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _stream(self, out, headers):
        """Raw byte stream from a live broadcast until it ends or the browser goes away."""
        q = out.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            for k, v in headers.items():
                self.send_header(k, str(v))
            self.end_headers()
            self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=1)
                except queue.Empty:
                    if self._client_gone():
                        break
                    continue
                if data is None:
                    break
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            out.unsubscribe(q)

    def _api_live_voice(self, qs):
        label = qs.get("channel", [""])[0].strip()
        out = live_hub.voice(label) if label else None
        if out is None:
            self._json(404, {"error": f"{label or 'That channel'} is not recording right now"})
            return
        self._stream(out, {"X-Sample-Rate": VOICE_RATE})

    def _tap_from(self, qs):
        try:
            return live_hub.tap(int(qs.get("id", ["0"])[0]))
        except ValueError:
            return None

    def _api_live_tap(self, qs):
        tap = self._tap_from(qs)
        if tap is None:
            self._json(404, {"error": "No such listening tap"})
            return
        self._stream(tap.out, {"X-Sample-Rate": TAP_RATE})

    def _api_live_spectrum(self):
        out, center = live_hub.spectrum_feed()
        if out is None:
            self._json(409, {"error": "The band view needs multi-channel capture running"})
            return
        self._stream(out, {"X-Center-Hz": center, "X-Span-Hz": SAMPLE_RATE, "X-Bins": SPECTRUM_BINS})

    def _api_live_taps_post(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "Invalid JSON"})
            return
        if "id" in body:                      # change the squelch of an open tap
            try:
                tap = live_hub.tap(int(body["id"]))
                if tap is None:
                    self._json(404, {"error": "No such listening tap"})
                    return
                tap.set_squelch(body.get("squelch_db"))
            except (TypeError, ValueError):
                self._json(400, {"error": "squelch_db must be a number"})
                return
            self._json(200, tap.info())
            return
        try:
            tap = live_hub.add_tap(str(body.get("frequency", "")), body.get("squelch_db"))
        except (LookupError, OverflowError) as e:
            self._json(409, {"error": str(e)})
        except (ValueError, PlanError) as e:
            self._json(400, {"error": str(e)})
        else:
            self._json(200, tap.info())

    def _api_live_taps_delete(self, qs):
        tap = self._tap_from(qs)
        if tap is None or not live_hub.remove_tap(tap.id):
            self._json(404, {"error": "No such listening tap"})
            return
        self._json(200, {"ok": True})

    def _api_log_sources(self):
        global process_runner
        self._json(200, {"sources": process_runner.log_queue.sources() if process_runner else ["system"]})

    def _api_frequencies(self):
        """Frequencies for the recordings filter: configured channels + those present in the archive."""
        configured = []
        for ch in (get_setting("channels", []) or []):
            if isinstance(ch, dict) and ch.get("frequency"):
                configured.append(str(ch["frequency"]))
        legacy = get_setting("frequency")
        found = set(configured)
        if legacy:
            found.add(str(legacy))
        if mongo_col is not None:
            try:
                found.update(f for f in mongo_col.distinct("frequency") if f)
            except Exception as e:
                log.warning(f"Mongo distinct(frequency) failed: {e}")
        for f in get_audio_files():
            parts = os.path.basename(f).split("-")
            if len(parts) > 1 and parts[1]:
                found.add(parts[1])
        def num(x):
            try:
                return float(x.rstrip("kMG"))
            except ValueError:
                return 0.0
        self._json(200, {"frequencies": sorted(found, key=num), "configured": configured})

    # ── Routing ───────────────────────────────────────────────────────────────
    def _login_required(self, path) -> bool:
        """Answer 401 (and return True) when login is on and this request has no valid session or token."""
        if not access.needs_login(path) or gate.allowed(self.headers.get("Cookie"), self.headers.get("Authorization")):
            return False
        self._json(401, {"error": "login required"})
        return True

    def _api_login(self):
        body = self._read_json_object()
        if body is None:
            return
        if not gate.enabled:
            self._json(200, {"ok": True, "required": False}); return
        token, wait = gate.login(body.get("password", ""), self.client_address[0])
        if wait:
            self._json(429, {"error": f"Too many wrong passwords; try again in {wait} s"}); return
        if not token:
            log.warning(f"Failed login from {self.client_address[0]}")
            self._json(401, {"error": "Wrong password"}); return
        data = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie", f"{access.COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                                       f"Max-Age={access.SESSION_DAYS * 86400}")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _api_logout(self):
        gate.logout(self.headers.get("Cookie"))
        self.send_response(200)
        self.send_header("Set-Cookie", f"{access.COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            p      = parsed.path
            qs     = urllib.parse.parse_qs(parsed.query)
            if self._login_required(p):
                return
            
            if p == "/api/auth":
                self._json(200, {"required": gate.enabled,
                                 "authenticated": gate.allowed(self.headers.get("Cookie"), self.headers.get("Authorization"))})
            elif p == "/health":
                self._text(200, "OK")
            elif p == "/metrics":
                totals, queued = uploader.counts()
                body = metrics.render(counters, status_snapshot(), totals, queued, STARTED).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif p == "/api/transcribe/status":
                self._api_transcribe_status(qs)
            elif p == "/api/audio_files":
                self._api_audio_files(qs)
            elif p == "/api/alert_status":
                self._api_alert_status()
            elif p == "/api/settings":
                self._api_settings_get()
            elif p == "/api/env":
                self._api_env_get()
            elif p == "/api/fs":
                self._api_fs_get(qs)
            elif p == "/api/sdr/devices":
                self._api_sdr_devices()
            elif p == "/api/logs":
                self._api_logs(qs)
            elif p == "/api/status":
                self._api_status()
            elif p == "/api/events":
                self._api_events()
            elif p == "/api/log_sources":
                self._api_log_sources()
            elif p == "/api/frequencies":
                self._api_frequencies()
            elif p == "/api/live/voice":
                self._api_live_voice(qs)
            elif p == "/api/live/tap":
                self._api_live_tap(qs)
            elif p == "/api/live/spectrum":
                self._api_live_spectrum()
            elif p == "/api/talkgroups":
                self._api_lists_get(qs)
            elif p == "/api/talkgroups/export":
                self._api_lists_export(qs)
            elif p == "/api/stats":
                self._api_stats(qs)
            elif p == "/api/uploads":
                recent, queued = uploader.recent()
                self._json(200, {"recent": recent, "queued": queued})
            elif p == "/api/live/transcripts":
                with _live_texts_lock:
                    items = list(_live_texts)
                self._json(200, {"items": items, "enabled": live_stt_enabled()})
            elif p == "/manifest.webmanifest":
                self._static(os.path.join(STATIC_DIR, "manifest.webmanifest"), "application/manifest+json")
            elif p == "/sw.js":
                self._service_worker()
            elif p.startswith("/js/"):
                self._static(safe_join(JS_DIR,  p[4:].split('?')[0]),  "application/javascript; charset=utf-8")
            elif p.startswith("/css/"):
                self._static(safe_join(CSS_DIR, p[5:].split('?')[0]),  "text/css; charset=utf-8")
            elif any(p.endswith(ext) for ext in IMAGE_EXTENSIONS):
                self._static(safe_join(STATIC_DIR, p.lstrip("/")), self._mime(p))
            elif any(p.endswith(ext) for ext in AUDIO_EXTENSIONS):
                self._audio(p)
            else:
                self._html(p)
        except Exception as e:
            log.error(f"Unhandled exception in GET {self.path}: {e}")
            self._json(500, {"error": "Internal server error occurred", "details": str(e)})

    def parse_request(self):
        """Every request, any method: refuse unknown Host names before anything is routed (DNS rebinding)."""
        if not super().parse_request():
            return False
        host = self.headers.get("Host")
        if host_allowed(host):
            return True
        name = str(host).strip()[:200]
        with _refused_hosts_lock:                          # once per name, at most REFUSED_HOSTS_LOGGED names
            new = name not in _refused_hosts and len(_refused_hosts) < REFUSED_HOSTS_LOGGED
            if new:
                _refused_hosts.add(name)
            full = new and len(_refused_hosts) == REFUSED_HOSTS_LOGGED
        if new:
            log.warning(f"Refused a request for host name {name!r} from {self.client_address[0]}: "
                        f"add it to ALLOWED_HOSTS to open the web UI by that name")
        if full:
            log.warning(f"{REFUSED_HOSTS_LOGGED} different host names refused; further ones are not logged")
        page = (f"This server was opened as \"{html.escape(name)}\", a name it is not set up for "
                "(protection against DNS rebinding). Open it by its IP address, or add the name to ALLOWED_HOSTS "
                "(for the Docker stacks: a .env file next to the compose file, then restart).").encode()
        self.send_response(421)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(page)
        self.close_connection = True
        return False

    def _cross_site(self) -> bool:
        """A browser request sent by another site: its Origin does not name this server."""
        origin = self.headers.get("Origin")
        return bool(origin) and urllib.parse.urlparse(origin).netloc != self.headers.get("Host", "")

    def _reject_cross_site(self, need_json: bool) -> bool:
        """State-changing requests must come from this page (or a non-browser client) and, for POST, be JSON:
        a JSON content type makes browsers ask first (CORS preflight), which this server never allows, so a page
        on another site cannot change settings or make this server send requests."""
        if self._cross_site():
            self._json(403, {"error": "cross-site request refused"}); return True
        if need_json and not self.headers.get("Content-Type", "").split(";")[0].strip().lower() == "application/json":
            self._json(415, {"error": "Content-Type must be application/json"}); return True
        return False

    def do_POST(self):
        try:
            if self._reject_cross_site(need_json=True):
                return
            p = urllib.parse.urlparse(self.path).path
            if self._login_required(p):
                return
            if p == "/api/login":
                self._api_login()
            elif p == "/api/logout":
                self._api_logout()
            elif p == "/api/transcribe":
                self._api_transcribe()
            elif p == "/api/settings":
                self._api_settings_post()
            elif p == "/api/live/taps":
                self._api_live_taps_post()
            elif p == "/api/alerts/test":
                self._api_alerts_test()
            elif p == "/api/talkgroups":
                self._api_lists_post()
            elif p == "/api/talkgroups/import":
                self._api_lists_import()
            else:
                self.send_error(404)
        except Exception as e:
            log.error(f"Unhandled exception in POST {self.path}: {e}")
            self._json(500, {"error": "Internal server error occurred", "details": str(e)})

    def do_DELETE(self):
        try:
            if self._reject_cross_site(need_json=False):
                return
            parsed = urllib.parse.urlparse(self.path)
            if self._login_required(parsed.path):
                return
            if parsed.path == "/api/live/taps":
                self._api_live_taps_delete(urllib.parse.parse_qs(parsed.query))
            else:
                self.send_error(404)
        except Exception as e:
            log.error(f"Unhandled exception in DELETE {self.path}: {e}")
            self._json(500, {"error": "Internal server error occurred", "details": str(e)})

    # ── API: audio files ──────────────────────────────────────────────────────
    def _api_audio_files(self, qs):
        try:
            page = max(1, int(qs.get("page", ["1"])[0]))
        except ValueError:
            page = 1
        page_size = get_setting("page_size", 10)
        search_q  = qs.get("search", [""])[0].strip()
        freq_q    = qs.get("frequency", [""])[0].strip()
        emergency_only = qs.get("emergency", [""])[0] in ("1", "true")
        call_f = call_filters(qs)

        if mongo_col is not None and search_q:
            query = {"$or": [
                {"$text": {"$search": search_q}},
                {"filename": {"$regex": search_q, "$options": "i"}}
            ]}
            if freq_q:
                query = {"$and": [query, {"frequency": freq_q}]}
            if emergency_only:
                query = {"$and": [query, {"emergency": True}]}
            if call_f:
                query = {"$and": [query, {f"call.{k}": v for k, v in call_f.items()}]}
            total = mongo_col.count_documents(query)
            pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
            page  = min(page, pages)
            sl    = (page - 1) * page_size
            
            cursor = mongo_col.find(query).sort("start", pymongo.DESCENDING)
            cursor = cursor.skip(sl).limit(page_size)
            
            docs = []
            for d in cursor:
                d.pop("_id", None)
                d["call"] = lists.annotate(d.get("call"))
                abs_p = os.path.abspath(os.path.join(audio_dir(), d["filename"]))
                with _active_transcriptions_lock:
                    d["is_transcribing"] = abs_p in _active_transcriptions
                docs.append(d)
                
            self._json(200, {
                "total":      total,
                "page":       page,
                "page_size":  page_size,
                "page_count": pages,
                "empty":      total == 0,
                "files":      docs,
            })
            return

        all_f     = get_audio_files()
        if freq_q:
            all_f = [f for f in all_f if os.path.basename(f).split("-")[1:2] == [freq_q]]
        
        if (search_q and mongo_col is None) or emergency_only or call_f:
            parsed_all = [parse_filename(f) for f in all_f]
            filtered = []
            lower_q = search_q.lower()
            for d in parsed_all:
                if emergency_only and not d["emergency"]:
                    continue
                if not call_matches(d, call_f):
                    continue
                if not lower_q or lower_q in d["filename"].lower() or (d["transcript"] and lower_q in d["transcript"].lower()):
                    filtered.append(d)
            all_f = filtered
            total = len(all_f)
            pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
            page = min(page, pages)
            sl = (page - 1) * page_size
            self._json(200, {
                 "total": total, "page": page, "page_size": page_size, "page_count": pages, "empty": total == 0, "files": all_f[sl:sl+page_size]
            })
            return
            
        total     = len(all_f)
        pages     = max(1, math.ceil(total / page_size)) if total > 0 else 1
        page      = min(page, pages)
        sl        = (page - 1) * page_size
        self._json(200, {
            "total":      total,
            "page":       page,
            "page_size":  page_size,
            "page_count": pages,
            "empty":      total == 0,
            "files":      [parse_filename(f) for f in all_f[sl:sl + page_size]],
        })

    # ── API: transcribe ───────────────────────────────────────────────────────
    def _api_transcribe(self):
        try:
            body     = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            abs_path = os.path.abspath(os.path.join("/", body.get("file", "").lstrip("/")))
        except Exception as e:
            self._json(400, {"error": f"Bad request: {e}"}); return
            
        if not is_under_audio_dir(abs_path):
            self._json(403, {"error": "Invalid file path"}); return
            
        with _active_transcriptions_lock:
            if abs_path in _active_transcriptions:
                self._json(202, {"status": "already_transcribing"})
                return
            _active_transcriptions.add(abs_path)
            
        def _bg_transcribe():
            try:
                transcribe_file(abs_path)
            finally:
                with _active_transcriptions_lock:
                    _active_transcriptions.discard(abs_path)
                    
        threading.Thread(target=_bg_transcribe, daemon=True).start()
        self._json(202, {"status": "accepted"})

    # ── API: transcribe status ────────────────────────────────────────────────
    def _api_transcribe_status(self, qs):
        rel_file = qs.get("file", [""])[0]
        if not rel_file:
            self._json(400, {"error": "Missing file parameter"})
            return
            
        abs_path = os.path.abspath(os.path.join("/", rel_file.lstrip("/")))
        if not is_under_audio_dir(abs_path):
            self._json(403, {"error": "Invalid file path"})
            return
        
        with _active_transcriptions_lock:
            is_active = abs_path in _active_transcriptions
            
        if is_active:
            self._json(200, {"status": "pending"})
            return
            
        tp = abs_path + ".transcript.json"
        if os.path.isfile(tp):
            try:
                with open(tp) as f:
                    td = json.load(f)
                self._json(200, {
                    "status": "done",
                    "text": td.get("text"),
                    "alerts": td.get("alerts", []),
                    "emergency": bool(td.get("alerts")),
                    "engine": td.get("engine"),
                    "language": td.get("language"),
                    "segments": td.get("segments", []),
                })
            except Exception:
                self._json(500, {"error": "Failed to read transcript"})
        else:
             self._json(200, {"status": "none"})

    # ── API: alert status ─────────────────────────────────────────────────────
    def _api_alert_status(self):
        with _alerts_lock:
            snap = list(_alerts)
        self._json(200, {"alerts": snap})

    def _api_alerts_test(self):
        """Send a test alert to the webhook ({"url": ...} tests an unsaved URL) and report what the receiver said."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except (ValueError, json.JSONDecodeError):
            body = {}
        url = body.get("url") if isinstance(body, dict) and isinstance(body.get("url"), str) else None
        ok, status, err = post_webhook({"event": "test", "file": None, "text": "Test alert from Digital Radio Monitor",
                                        "keywords": [], "timestamp": datetime.now().isoformat()}, url=url)
        self._json(200, {"ok": ok, "status": status, "error": err})

    # ── API: settings GET ─────────────────────────────────────────────────────
    def _api_settings_get(self):
        snap = public_settings()
        snap["ai_available"] = AI_AVAILABLE
        self._json(200, snap)

    # ── API: env GET ──────────────────────────────────────────────────────────
    def _api_env_get(self):
        # Return ONLY explicitly safe, project-relevant environment variables.
        # Allowlist is safer than a blocklist which would miss MONGO_URL, PATH, etc.
        safe_keys = ["FREQ", "GAIN", "PPM", "BANDWIDTH", "SQUELCH_RMS", "INDEX",
                     "DECODER_MODE", "STT_MODE", "STT_LANGUAGE", "STT_ENGINE", "PORT", "PAGE_SIZE", "EMERGENCY_KEYWORDS",
                     "TERM", "TZ"]
        clean_env = {k: os.environ[k] for k in safe_keys if k in os.environ}
        self._json(200, {"env": clean_env})


    # ── API: settings POST ────────────────────────────────────────────────────
    # ── API: statistics ───────────────────────────────────────────────────────
    _stats_cache = {}
    _stats_lock = threading.Lock()

    def _api_stats(self, qs):
        """?days=1..90 (default 7)&tz=<minutes east of UTC, the viewer's>. Recordings are picked by file time; results
        are cached for 60 s."""
        try:
            days = min(90, max(1, int(qs.get("days", ["7"])[0])))
            tz = qs.get("tz", [None])[0]
            tz = None if tz in (None, "") else max(-14 * 60, min(14 * 60, int(tz)))
        except ValueError:
            self._json(400, {"error": "days and tz must be numbers"}); return
        cls = type(self)
        with cls._stats_lock:
            hit = cls._stats_cache.get((days, tz))
            if hit and time.time() - hit[0] < 60:
                self._json(200, hit[1]); return
            since = time.time() - days * 86400
            items = []
            for path in get_audio_files():           # newest first
                try:
                    if os.path.getmtime(path) < since:
                        break
                except OSError:
                    continue
                items.append(parse_filename(path))
            data = stats.summarize(items, days, tz)
            cls._stats_cache[(days, tz)] = (time.time(), data)
        self._json(200, data)

    # ── API: talkgroup and radio ID lists ─────────────────────────────────────
    def _list_kind(self, value):
        if value not in talkgroups.KINDS:
            self._json(400, {"error": f"kind must be one of {', '.join(talkgroups.KINDS)}"})
            return None
        return value

    def _read_json_object(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except Exception as e:
            self._json(400, {"error": f"Bad request: {e}"}); return None
        if not isinstance(body, dict):
            self._json(400, {"error": "Bad request: expected a JSON object"}); return None
        return body

    def _api_lists_get(self, qs):
        """?kind=talkgroups|radio_ids&q=<text in ID, name, tag, category>&offset=&limit= (at most 500)."""
        kind = self._list_kind(qs.get("kind", ["talkgroups"])[0])
        if not kind:
            return
        q = qs.get("q", [""])[0].strip().lower()
        try:
            offset = max(0, int(qs.get("offset", ["0"])[0]))
            limit = min(500, max(1, int(qs.get("limit", ["200"])[0])))
        except ValueError:
            self._json(400, {"error": "offset and limit must be numbers"}); return
        items = sorted(lists.items(kind), key=lambda i: (isinstance(i["id"], str), i["id"]))
        if q:
            items = [i for i in items if any(q in str(v).lower() for k, v in i.items() if k != "record" and v is not None)]
        self._json(200, {"kind": kind, "total": len(items), "items": items[offset:offset + limit],
                         "record_unknown": get_setting("record_unknown_talkgroups", True)})

    def _api_lists_post(self):
        """{"kind", "upsert": [items], "delete": [ids]}: edit single rows."""
        body = self._read_json_object()
        if body is None:
            return
        kind = self._list_kind(body.get("kind"))
        if not kind:
            return
        upsert, delete = body.get("upsert") or [], body.get("delete") or []
        if not isinstance(upsert, list) or not isinstance(delete, list) or not all(isinstance(i, dict) for i in upsert):
            self._json(400, {"error": "upsert must be a list of objects and delete a list of IDs"}); return
        try:
            count = lists.change(kind, upsert=upsert, delete=delete)
        except talkgroups.ListError as e:
            self._json(400, {"error": str(e)}); return
        self._json(200, {"ok": True, "total": count})

    def _api_lists_import(self):
        """{"kind", "csv": "<file text>", "replace": bool}: dsd-fme group.csv, trunk-recorder or RadioReference
        talkgroups, trunk-recorder unit tags."""
        body = self._read_json_object()
        if body is None:
            return
        kind = self._list_kind(body.get("kind"))
        if not kind:
            return
        try:
            items = talkgroups.parse_csv(kind, str(body.get("csv", "")))
        except (talkgroups.ListError, csv.Error) as e:
            self._json(400, {"error": f"Could not read the file: {e}"}); return
        count = lists.change(kind, upsert=items, replace=bool(body.get("replace")))
        log.info(f"Imported {len(items)} {kind} ({'replacing' if body.get('replace') else 'merged'}), {count} in the list")
        self._json(200, {"ok": True, "imported": len(items), "total": count})

    def _api_lists_export(self, qs):
        kind = self._list_kind(qs.get("kind", ["talkgroups"])[0])
        if not kind:
            return
        items = sorted(lists.items(kind), key=lambda i: (isinstance(i["id"], str), i["id"]))
        body = talkgroups.to_csv(kind, items).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{kind}.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _api_settings_post(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except Exception as e:
            self._json(400, {"error": f"Bad request: {e}"}); return
        if not isinstance(body, dict):
            self._json(400, {"ok": False, "error": "Bad request: expected a JSON object"}); return
        if body.get("channels"):
            try:
                plan_channels(body["channels"], DECODER_MODES)
            except PlanError as e:
                self._json(400, {"ok": False, "error": f"Invalid channels: {e}"}); return
        if "alert_rules" in body:
            try:
                if not isinstance(body["alert_rules"], list):
                    raise alerts.RuleError("alert_rules must be a list")
                for r in body["alert_rules"]:
                    alerts.clean_rule(r)
            except alerts.RuleError as e:
                self._json(400, {"ok": False, "error": f"Invalid alert rules: {e}"}); return
        try:
            with _settings_lock:
                if "uploads" in body:
                    clean_uploads(body["uploads"])
                if "mqtt" in body:
                    mqtt.clean_config(body["mqtt"], _settings.get("mqtt"), uploads.MASK)
                if "device_index" in body:
                    rtl.clean_device(body["device_index"])
                if "trunked_systems" in body or "device_index" in body or "conventional_enabled" in body:
                    merged = {**_settings, **body}
                    trunking.clean_systems(merged.get("trunked_systems") or [], conventional_device(merged))
        except ValueError as e:
            self._json(400, {"ok": False, "error": str(e)}); return
        update_settings(body)
        log.info(f"Settings updated: {list(body.keys())}")
        self._json(200, {"ok": True, "settings": public_settings()})

    # ── Static / audio / HTML ─────────────────────────────────────────────────
    def _audio(self, path):
        abs_p = os.path.abspath(os.path.join("/", path.lstrip("/")))
        if not is_under_audio_dir(abs_p):         # only the archive is playable, not arbitrary audio files on disk
            self.send_error(404); return
        ext   = os.path.splitext(abs_p)[1].lower()
        mime  = "audio/wav" if ext == ".wav" else "audio/mpeg"
        try:
            size = os.path.getsize(abs_p)
            range_header = self.headers.get("Range")
            if range_header:
                m = re.match(r"bytes=(\d*)-(\d*)", range_header)
                if m:
                    start = int(m.group(1)) if m.group(1) else 0
                    end   = int(m.group(2)) if m.group(2) else size - 1
                    end   = min(end, size - 1)
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type",   mime)
                    self.send_header("Content-Range",  f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Accept-Ranges",  "bytes")
                    self.end_headers()
                    with open(abs_p, "rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                    return
            # Full response (no Range or malformed Range header)
            self.send_response(200)
            self.send_header("Content-Type",   mime)
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges",  "bytes")
            self.end_headers()
            with open(abs_p, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except FileNotFoundError: self.send_error(404)
        except PermissionError:   self.send_error(403)
        except (BrokenPipeError, ConnectionResetError): pass

    def _static(self, abs_path, mime):
        if abs_path is None:                      # path escaped its base directory
            self.send_error(404); return
        try:
            size  = os.path.getsize(abs_path)
            mtime = os.path.getmtime(abs_path)
            etag  = f'"{int(mtime)}-{size}"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type",   mime)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control",  "no-cache")
            self.send_header("ETag",           etag)
            self.end_headers()
            with open(abs_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except FileNotFoundError: self.send_error(404)
        except PermissionError:   self.send_error(403)
        except (BrokenPipeError, ConnectionResetError): pass

    def _service_worker(self):
        """Served from the root so its scope covers the whole app; never cached by the browser."""
        try:
            with open(os.path.join(STATIC_DIR, "sw.js"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Service-Worker-Allowed", "/")
            self.end_headers()
            self.wfile.write(body)
        except FileNotFoundError: self.send_error(404)
        except (BrokenPipeError, ConnectionResetError): pass

    def _html(self, path):
        fname    = "index.html" if path in ("/", "") else path.lstrip("/")
        abs_path = safe_join(HTML_DIR, fname)
        if abs_path is None:
            self.send_error(404); return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            with open(abs_path, "rb") as f: self.wfile.write(f.read())
        except FileNotFoundError: self.send_error(404)
        except PermissionError:   self.send_error(403)
        except (BrokenPipeError, ConnectionResetError): pass

    def _json(self, code, data):
        try:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type",   "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _text(self, code, text):
        try:
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Type",   "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    @staticmethod
    def _mime(path):
        return {".ico":"image/x-icon",".jpg":"image/jpeg",".jpeg":"image/jpeg",
                ".png":"image/png",".gif":"image/gif",".svg":"image/svg+xml",
                ".webp":"image/webp"}.get(os.path.splitext(path)[1].lower(),
                                          "application/octet-stream")

# ── Background auto-transcription ─────────────────────────────────────────────
def _auto_transcribe_worker():
    """Scans for untranscribed files every 30 s and dispatches them as background threads.

    Previously called transcribe_file() synchronously which blocked the entire scan
    for the full Whisper inference duration (potentially minutes per file).  Now we
    use the same _active_transcriptions guard that /api/transcribe uses, so:
      - The directory walk completes quickly regardless of inference time.
      - Manual transcription requests from the browser compete fairly for the engine (_engine_turns).
    """
    log.info("Auto-transcription worker started.")
    import time
    while True:
        try:
            if get_setting("auto_transcribe", True):
                for root, _, files in os.walk(audio_dir()):
                    for fn in files:
                        if os.path.splitext(fn)[1].lower() not in AUDIO_EXTENSIONS:
                            continue
                        ap = os.path.join(root, fn)
                        if os.path.isfile(ap + ".transcript.json"):
                            continue  # already done
                        with _active_transcriptions_lock:
                            if ap in _active_transcriptions:
                                continue  # already in-flight
                            _active_transcriptions.add(ap)

                        def _auto_bg(path=ap):
                            try:
                                transcribe_file(path)
                            finally:
                                with _active_transcriptions_lock:
                                    _active_transcriptions.discard(path)

                        threading.Thread(target=_auto_bg, daemon=True).start()
        except Exception as e:
            log.error(f"Auto-transcription error: {e}")
        time.sleep(30)

# ── Entrypoint ─────────────────────────────────────────────────────────────────
process_runner = None
live_hub = None

def _handle_sigterm(signum, frame):
    # Docker sends SIGTERM (not SIGINT) on stop/recreate, straight to this process
    # (it's PID 1 via the entrypoint's `exec`). Without this handler, Python's default
    # disposition kills the process immediately mid-recording, leaving the active
    # .wav.tmp orphaned (never renamed, never picked up for MP3 conversion).
    # Join the runner thread so the in-flight recording gets finalized before we exit.
    log.info(f"Received signal {signum}, shutting down gracefully...")
    if live_hub:
        live_hub.close()
    if process_runner:
        process_runner.stop()
        if process_runner.monitor_thread:
            process_runner.monitor_thread.join(timeout=20)
        # Give the async MP3 encode a bounded window to finish too; if it
        # doesn't make it, _process_wav's own error handling already leaves
        # the finalized .wav in place rather than losing anything.
        process_runner.join_processing(12)
    os._exit(0)

if __name__ == "__main__":
    _load_settings()
    if not AI_AVAILABLE:
        log.warning(f"32-bit ARM detected ({platform.machine()}) — AI/STT support disabled. System running in audio-archive-only mode.")
    IP   = os.environ.get("IP_ADDRESS", "0.0.0.0")
    PORT = int(os.environ.get("PORT", 80))

    # Ensure voices directory exists so the API returns [] instead of erroring
    os.makedirs(audio_dir(), exist_ok=True)

    threading.Thread(target=_sync_mongo,             daemon=True).start()
    threading.Thread(target=get_stt_engine,          daemon=True).start()
    threading.Thread(target=_auto_transcribe_worker, daemon=True).start()

    # Spin up DSD Runner Python Orchestrator
    process_runner = DSDRunner(SETTINGS_FILE, ROOT_DIR)
    process_runner.on_recording = _on_recording
    live_hub = LiveHub(process_runner, process_runner.log_queue.append)
    LiveTranscriber(live_hub, process_runner, live_stt_enabled, transcribe_live, _on_live_transcript,
                    process_runner.log_queue.append)
    process_runner.start()
    signal.signal(signal.SIGTERM, _handle_sigterm)
    threading.Thread(target=_status_broadcaster, daemon=True).start()
    threading.Thread(target=_retention_worker, daemon=True).start()

    # Threaded: event streams stay open for as long as a browser tab does.
    http.server.ThreadingHTTPServer.daemon_threads = True
    try:
        with http.server.ThreadingHTTPServer((IP, PORT), Server) as httpd:
            httpd.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            log.info(f"Listening on http://{IP}:{PORT}")
            log.info(f"Settings: {SETTINGS_FILE}")
            log.info(f"STT language: {get_setting('stt_language')} | engine: {get_setting('stt_engine')} | "
                     f"Whisper mode: {get_setting('stt_mode')} | Auto-transcribe: {get_setting('auto_transcribe')}")
            log.info(f"Emergency keywords: {', '.join(get_setting('emergency_keywords', []))}")
            httpd.serve_forever()
    except OSError as e:
        log.critical(f"Cannot start server: {e}")
    except KeyboardInterrupt:
        if process_runner:
            process_runner.stop()
        log.info("Stopped.")
