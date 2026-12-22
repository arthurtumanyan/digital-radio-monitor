"""Per-call recordings.

In call mode dsd-fme writes one WAV per call and slot (-P, into the folder given with -7) and appends a line per
finished call to an event log (-J). A call's file is written as TEMP_<date>_<time>_<n> and renamed when the call
ends to <date>_<time>_<n>_<system>_<GROUP|PRIVATE>_TGT_<target>_SRC_<source>.wav, right after its event line was
written. This module reads both and turns a finished file into call metadata. No I/O beyond the files named."""
import os
import re
import time
import wave
from collections import deque
from datetime import datetime

CALL_FILE_RE = re.compile(
    r"^(?P<date>\d{8})_(?P<time>\d{6})_\d+_(?P<sys>.*?)_(?P<kind>GROUP|PRIVATE)?_TGT_(?P<tgt>.*)_SRC_(?P<src>.*)\.wav$")
EVENT_RE = re.compile(r"^(?P<date>\d{4}-\d\d-\d\d) (?P<time>\d\d:\d\d:\d\d) (?P<rest>.*)$")
PROTO_RE = re.compile(r"^(?P<proto>.*?)\s+(?:CC:|TGT:|AFS:)")
TGT_RE = re.compile(r"TGT:\s*(?P<v>.*?)\s*(?:;|(?=\sSRC:))")
SRC_RE = re.compile(r"SRC:\s*(?P<v>.*?)\s*(?:;|(?=\s(?:CAN:|Slot\s\d))|$)")
FIELD_RES = {
    "algorithm": re.compile(r"\bALG:\s*(\w+);"),
    "key_id": re.compile(r"\bKID:\s*(\w+);"),
    "color_code": re.compile(r"\bCC:\s*(\d+);"),
    "nac": re.compile(r"\bNAC:\s*(\w+);"),
    "ran": re.compile(r"\bRAN:\s*(\d+);"),
    "slot": re.compile(r"\bSlot (\d);"),
    "talkgroup_name": re.compile(r"\bTName:\s*(.*?);\s*Mode:"),
}
FREQ_RE = re.compile(r"\bFreq:\s*(\d+(?:\.\d+)?) MHz;")   # written by dsd-fme builds that log it when trunking or scanning
WAV_HEADER_BYTES = 44
EVENT_MATCH_WINDOW_S = 120


def _id_value(raw):
    """dsd-fme writes numeric IDs zero-padded in the event log and plain in file names; strings (YSF, dPMR, M17,
    D-STAR) are space-padded. Numbers become int so both sides compare equal."""
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else raw


def _local_epoch(text, fmt):
    try:
        return int(time.mktime(datetime.strptime(text, fmt).timetuple()))
    except ValueError:
        return None


def parse_call_filename(name):
    """Fields of a finished per-call file name, or None for any other name (TEMP_ files included).
    `time` is when dsd-fme last updated the call, which is its end."""
    m = CALL_FILE_RE.match(name)
    if not m:
        return None
    return {
        "time": _local_epoch(m["date"] + m["time"], "%Y%m%d%H%M%S"),
        "system_id": m["sys"],
        "call_type": (m["kind"] or "").lower() or None,
        "talkgroup": _id_value(m["tgt"]),
        "source": _id_value(m["src"]),
    }


def parse_event_line(line):
    """One voice call line of the dsd-fme event log as a dict, or None for anything else (start-up notices,
    data calls, continuation lines)."""
    m = EVENT_RE.match(line.rstrip("\n"))
    if not m:
        return None
    rest = m["rest"]
    tgt, src = TGT_RE.search(rest), SRC_RE.search(rest)
    if not tgt or not src:
        return None
    proto = PROTO_RE.match(rest)
    ev = {
        "time": _local_epoch(f"{m['date']} {m['time']}", "%Y-%m-%d %H:%M:%S"),
        "protocol": proto["proto"].strip() if proto else None,
        "talkgroup": _id_value(tgt["v"]),
        "source": _id_value(src["v"]),
        "encrypted": "ENC;" in rest or "Scrambler Enc;" in rest,
        "emergency": re.search(r"\bEmergency\b", rest) is not None,
        "call_type": "group" if "Group;" in rest else "private" if "Private;" in rest else None,
    }
    for key, rx in FIELD_RES.items():
        f = rx.search(rest)
        ev[key] = f.group(1).strip() if f else None
    if ev["slot"] is not None:
        ev["slot"] = int(ev["slot"])
    if ev["color_code"] is not None:
        ev["color_code"] = int(ev["color_code"])
    if ev["ran"] is not None:
        ev["ran"] = int(ev["ran"])
    freq = FREQ_RE.search(rest)
    ev["frequency"] = f"{float(freq.group(1)):.4f}M" if freq else None
    return ev


class EventLog:
    """Follows the event log dsd-fme appends to and keeps the most recent call events for matching."""

    def __init__(self, path, keep=200):
        self.path = path
        self.pos = 0
        self.pending = ""
        self.events = deque(maxlen=keep)

    def poll(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.pos:                      # truncated: a new decoder started writing it from scratch
            self.pos, self.pending = 0, ""
        if size == self.pos:
            return
        with open(self.path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(self.pos)
            data = f.read()
            self.pos = f.tell()
        lines = (self.pending + data).split("\n")
        self.pending = lines.pop()
        for line in lines:
            ev = parse_event_line(line)
            if ev:
                ev["claimed"] = False
                self.events.append(ev)
            elif self.events and line.startswith(" "):
                text = line.strip()
                last = self.events[-1]
                if text.startswith("Talker Alias:"):
                    last["talker_alias"] = text.split(":", 1)[1].strip()
                elif text.startswith("GPS:"):
                    last["gps"] = text.split(":", 1)[1].strip()

    def claim(self, talkgroup, source, end_ts):
        """Newest unclaimed event of this talkgroup and source written near end_ts; marks it used."""
        for ev in reversed(self.events):
            if ev["claimed"] or ev["talkgroup"] != talkgroup or ev["source"] != source:
                continue
            if end_ts is not None and ev["time"] is not None and abs(ev["time"] - end_ts) > EVENT_MATCH_WINDOW_S:
                continue
            ev["claimed"] = True
            return ev
        return None


def wav_seconds(path):
    """Audio length of a finished WAV, 0.0 when it holds no audio or cannot be read."""
    try:
        with wave.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except (OSError, EOFError, wave.Error):
        return 0.0


def split_wav(path, max_seconds):
    """Split a WAV longer than max_seconds into parts of at most max_seconds next to it.
    Returns [(part_path, offset_seconds, seconds)]; the original is removed when it was split."""
    with wave.open(path, "rb") as w:
        params = w.getparams()
        rate = params.framerate
        per_part = max(1, int(max_seconds * rate))
        if params.nframes <= per_part:
            return [(path, 0.0, params.nframes / float(rate))]
        stem = path[:-4]
        parts, offset, index = [], 0, 1
        while offset < params.nframes:
            frames = w.readframes(per_part)
            n = len(frames) // (params.sampwidth * params.nchannels)
            if n == 0:
                break
            part = f"{stem}_part{index}.wav"
            with wave.open(part, "wb") as out:
                out.setparams(params)
                out.writeframes(frames)
            parts.append((part, offset / float(rate), n / float(rate)))
            offset += n
            index += 1
    os.remove(path)
    return parts


def newest_temp(call_dir):
    """The per-call file dsd-fme wrote to most recently, for live listening; None when there is none."""
    best, best_mtime = None, -1.0
    try:
        entries = list(os.scandir(call_dir))
    except OSError:
        return None
    for e in entries:
        if e.name.startswith("TEMP_"):
            try:
                mt = e.stat().st_mtime
            except OSError:
                continue
            if mt > best_mtime:
                best, best_mtime = e.path, mt
    return best


def call_metadata(name_info, event, frequency, decoder_mode, start, end):
    """Sidecar content for one call (or one part of a split call)."""
    event = event or {}
    meta = {
        "frequency": frequency,
        "decoder_mode": decoder_mode,
        "protocol": event.get("protocol"),
        "system_id": name_info.get("system_id") or None,
        "talkgroup": name_info.get("talkgroup"),
        "source": name_info.get("source"),
        "call_type": event.get("call_type") or name_info.get("call_type"),
        "slot": event.get("slot"),
        "encrypted": bool(event.get("encrypted")),
        "algorithm": event.get("algorithm"),
        "key_id": event.get("key_id"),
        "emergency": bool(event.get("emergency")),
        "color_code": event.get("color_code"),
        "nac": event.get("nac"),
        "ran": event.get("ran"),
        "talkgroup_name": event.get("talkgroup_name"),
        "talker_alias": event.get("talker_alias"),
        "gps": event.get("gps"),
        "start": int(start),
        "end": int(end),
        "duration": round(max(0.0, end - start), 2),
        "event_matched": bool(event),
    }
    return meta


def name_token(value):
    """A talkgroup or radio ID made safe for one '-'-separated part of an archive file name."""
    return re.sub(r"[^0-9A-Za-z]+", "", str(value)) or "x"
