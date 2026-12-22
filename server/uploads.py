"""Sending finished calls to other services: Rdio Scanner, OpenMHz and Broadcastify Calls.

Each target is a settings entry {"id", "type", "enabled", "url", "system", "api_key", "allow", "deny"}. Calls
without call metadata (time slices) are never uploaded. The Uploader runs one background worker with a few retries
per call and keeps the last results for the web UI."""
import fnmatch
import json
import os
import secrets
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

TYPES = {
    "rdioscanner": "Rdio Scanner",
    "openmhz": "OpenMHz",
    "broadcastify": "Broadcastify Calls",
}
DEFAULT_URLS = {
    "openmhz": "https://api.openmhz.com",
    "broadcastify": "https://api.broadcastify.com/call-upload",
}
MASK = "********"
RETRIES = 3
RETRY_WAIT_S = 10
TIMEOUT_S = 30


class TargetError(ValueError):
    pass


def clean_target(raw, previous=None):
    """A stored target from user input. An api_key of MASK keeps the key of the target with the same id."""
    if not isinstance(raw, dict):
        raise TargetError("an upload target must be an object")
    kind = str(raw.get("type", "")).strip().lower()
    if kind not in TYPES:
        raise TargetError(f"unknown upload type {kind!r} (one of {', '.join(TYPES)})")
    url = str(raw.get("url") or DEFAULT_URLS.get(kind, "")).strip().rstrip("/")
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise TargetError(f"{TYPES[kind]}: the URL must start with http:// or https://")
    system = str(raw.get("system", "")).strip()
    if not system:
        raise TargetError(f"{TYPES[kind]}: the system ID{' (short name)' if kind == 'openmhz' else ''} is missing")
    if kind != "openmhz" and not system.isdigit():
        raise TargetError(f"{TYPES[kind]}: the system ID must be a number")
    key = str(raw.get("api_key", "")).strip()
    tid = str(raw.get("id") or "").strip() or secrets.token_hex(4)
    if key == MASK:
        key = (previous or {}).get(tid, {}).get("api_key", "")
    if not key:
        raise TargetError(f"{TYPES[kind]}: the API key is missing")
    globs = lambda v: [str(g).strip() for g in (v or []) if str(g).strip()]
    return {"id": tid, "type": kind, "enabled": raw.get("enabled", True) is not False, "url": url, "system": system,
            "api_key": key, "allow": globs(raw.get("allow")), "deny": globs(raw.get("deny"))}


def masked(targets):
    """Targets as the settings API shows them: keys replaced by MASK."""
    return [dict(t, api_key=MASK if t.get("api_key") else "") for t in targets or []]


def wants(target, call):
    """Whether a call goes to this target: enabled, has a talkgroup, matches an allow glob (if any) and no deny glob."""
    if not target.get("enabled") or not call or call.get("talkgroup") is None:
        return False
    tg = str(call["talkgroup"])
    if target["allow"] and not any(fnmatch.fnmatchcase(tg, g) for g in target["allow"]):
        return False
    return not any(fnmatch.fnmatchcase(tg, g) for g in target["deny"])


def multipart(fields, files):
    """multipart/form-data body. fields: {name: value}; files: {name: (filename, mime, bytes)}."""
    boundary = "----drm" + secrets.token_hex(12)
    out = []
    for name, value in fields.items():
        if value is None:
            continue
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, (filename, mime, data) in files.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                   f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def _http(url, data=None, headers=None, method="POST"):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "digital-radio-monitor", **(headers or {})},
                                 method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return r.status, r.read().decode("utf-8", "replace").strip()


def freq_hz(freq):
    """'446.2250M' -> 446225000; '144.150k' -> 144150; bare numbers are Hz."""
    text = str(freq or "").strip()
    scale = {"M": 1e6, "k": 1e3, "K": 1e3, "G": 1e9}.get(text[-1:], 1)
    try:
        return int(round(float(text[:-1] if scale != 1 else text) * scale))
    except ValueError:
        return 0


def to_m4a(path):
    """AAC copy of a recording for services that want it; None if ffmpeg failed. The caller removes the file."""
    fd, out = tempfile.mkstemp(suffix=".m4a")
    os.close(fd)
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path, "-ac", "1", "-c:a", "aac", "-b:a", "32k", out]
    try:
        ok = subprocess.run(cmd, capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        os.remove(out)
        return None
    return out


def _rdioscanner(t, call, audio, name, mime):
    fields = {
        "key": t["api_key"], "system": t["system"], "talkgroup": call["talkgroup"],
        "dateTime": datetime.fromtimestamp(call["start"], timezone.utc).isoformat().replace("+00:00", "Z"),
        "frequency": freq_hz(call.get("frequency")), "source": call.get("source"),
        "talkgroupLabel": call.get("talkgroup_alias") or call.get("talkgroup_name"),
        "talkgroupTag": call.get("talkgroup_tag"), "talkgroupGroup": call.get("talkgroup_category"),
        "audioName": name, "audioType": mime,
        "sources": json.dumps([{"pos": 0, "src": call.get("source"), "tag": call.get("source_alias") or ""}]),
    }
    body, ctype = multipart(fields, {"audio": (name, mime, audio)})
    status, text = _http(t["url"] + "/api/call-upload", body, {"Content-Type": ctype})
    return status == 200, text


def _openmhz(t, call, audio, name, mime):
    fields = {
        "api_key": t["api_key"], "talkgroup_num": call["talkgroup"], "freq": freq_hz(call.get("frequency")),
        "start_time": call["start"], "stop_time": call["end"], "call_length": round(call.get("duration", 0)),
        "emergency": 1 if call.get("emergency") else 0, "error_count": 0, "spike_count": 0,
        "source_list": json.dumps([{"pos": 0, "src": call.get("source")}]), "patch_list": "[]",
    }
    body, ctype = multipart(fields, {"call": (name, mime, audio)})
    status, text = _http(f"{t['url']}/{urllib.parse.quote(t['system'])}/upload", body, {"Content-Type": ctype})
    return status == 200, text


def _broadcastify(t, call, audio, name, mime):
    fields = {
        "apiKey": t["api_key"], "systemId": t["system"], "callDuration": round(call.get("duration", 0), 1),
        "ts": call["start"], "tg": call["talkgroup"], "src": call.get("source"),
        "freq": round(freq_hz(call.get("frequency")) / 1e6, 6), "enc": "m4a" if mime == "audio/aac" else "mp3",
    }
    alias = call.get("source_alias")
    if alias:
        fields["srcId_alias"] = alias[:16]
    body, ctype = multipart(fields, {})
    status, text = _http(t["url"], body, {"Content-Type": ctype})
    code, _, put_url = text.partition(" ")
    if status != 200 or code != "0" or not put_url.strip().startswith("https://"):
        return False, text
    status, _ = _http(put_url.strip(), audio, {"Content-Type": mime}, method="PUT")
    return status == 200, "uploaded"


SENDERS = {"rdioscanner": _rdioscanner, "openmhz": _openmhz, "broadcastify": _broadcastify}
WANTS_AAC = {"openmhz", "broadcastify"}


def send(target, call, path):
    """Upload one recording to one target. Returns (ok, message)."""
    m4a = to_m4a(path) if target["type"] in WANTS_AAC else None
    src = m4a or path
    mime = "audio/aac" if m4a else ("audio/mpeg" if src.endswith(".mp3") else "audio/wav")
    if target["type"] in WANTS_AAC and mime == "audio/wav":
        return False, "the service takes M4A or MP3 and ffmpeg could not convert the recording"
    name = os.path.splitext(os.path.basename(path))[0] + os.path.splitext(src)[1]
    try:
        with open(src, "rb") as f:
            audio = f.read()
        return SENDERS[target["type"]](target, call, audio, name, mime)
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'replace').strip()[:200]}"
    except (urllib.error.URLError, OSError) as e:
        return False, f"could not connect ({getattr(e, 'reason', e)})"
    finally:
        if m4a:
            os.remove(m4a)


class Uploader:
    """One worker thread; each queued (path, call) goes to every target that wants it, with retries."""

    def __init__(self, targets, log):
        self.targets = targets              # callable returning the current target list
        self.log = log
        self.queue = deque(maxlen=500)
        self.results = deque(maxlen=50)
        self.totals = {}                    # (target label, ok) -> finished uploads, for /metrics
        self.wake = threading.Event()
        self.lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def submit(self, path, call):
        jobs = [t for t in self.targets() if wants(t, call)]
        if not jobs:
            return 0
        with self.lock:
            for t in jobs:
                self.queue.append((path, call, t, 1))
        self.wake.set()
        return len(jobs)

    def recent(self):
        with self.lock:
            return list(self.results), len(self.queue)

    def counts(self):
        with self.lock:
            return dict(self.totals), len(self.queue)

    def _run(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            while True:
                with self.lock:
                    if not self.queue:
                        break
                    path, call, target, attempt = self.queue.popleft()
                if not os.path.exists(path):
                    continue
                ok, msg = send(target, call, path)
                label = f"{TYPES[target['type']]} ({target['system']})"
                entry = {"time": datetime.now().isoformat(timespec="seconds"), "target": label,
                         "file": os.path.basename(path), "talkgroup": call.get("talkgroup"), "ok": ok, "message": msg[:300]}
                if ok:
                    self.log(f"Uploaded {entry['file']} to {label}")
                elif attempt < RETRIES:
                    self.log(f"Upload of {entry['file']} to {label} failed ({msg}); try {attempt + 1} of {RETRIES} in {RETRY_WAIT_S * attempt} s")
                    threading.Timer(RETRY_WAIT_S * attempt, self._retry, (path, call, target, attempt + 1)).start()
                    continue
                else:
                    self.log(f"Upload of {entry['file']} to {label} failed after {RETRIES} tries: {msg}")
                with self.lock:
                    self.results.appendleft(entry)
                    self.totals[(label, ok)] = self.totals.get((label, ok), 0) + 1

    def _retry(self, path, call, target, attempt):
        with self.lock:
            self.queue.append((path, call, target, attempt))
        self.wake.set()

