"""Prometheus text exposition for GET /metrics: counters kept since start plus gauges read from the live status."""
import threading


def _escape(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels):
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in sorted(labels.items())) + "}"


def _number(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    return repr(float(v))


class Counters:
    """Monotonic counters by name and label set, safe to bump from any thread."""
    HELP = {
        "drm_recordings_total": "Recordings archived.",
        "drm_calls_total": "Calls archived (call recording mode and trunked systems).",
        "drm_call_seconds_total": "Seconds of call audio archived.",
        "drm_alerts_total": "Alerts raised, by rule (keyword for emergency keywords in transcripts).",
    }

    def __init__(self):
        self.values = {}
        self.lock = threading.Lock()

    def inc(self, name, labels=None, by=1):
        key = (name, tuple(sorted((labels or {}).items())))
        with self.lock:
            self.values[key] = self.values.get(key, 0) + by

    def samples(self):
        with self.lock:
            items = sorted(self.values.items())
        for (name, labels), v in items:
            yield name, dict(labels), v


def render(counters, status, upload_totals, upload_queue, started):
    """The whole /metrics body. status is status_snapshot(); upload_totals maps (target, ok) to a count."""
    families = {}                       # name -> header lines + samples; the format wants each family together

    def sample(name, kind, help_text, labels, value):
        if value is None:
            return
        lines = families.setdefault(name, [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"])
        lines.append(f"{name}{_labels(labels)} {_number(value)}")

    sample("drm_start_time_seconds", "gauge", "Unix time the server started.", None, started)
    sample("drm_capture_mode", "gauge", "Capture mode in use (1 for the current one).", {"mode": status.get("mode")}, 1)
    for ch in status.get("channels", []):
        lab = {"frequency": ch["frequency"], "decoder_mode": ch.get("decoder_mode", "")}
        sample("drm_channel_up", "gauge", "Channel decoder running (1) or not (0).", lab, ch.get("state") == "running")
        sample("drm_channel_level_db", "gauge", "Channel signal level in dBFS.", lab, ch.get("level_db"))
        sample("drm_channel_noise_db", "gauge", "Channel noise floor in dBFS.", lab, ch.get("noise_db"))
        sample("drm_channel_squelch_open", "gauge", "Channel squelch open (1) or closed (0).", lab, ch.get("gate_open"))
        sample("drm_channel_realtime_ratio", "gauge", "Audio produced per second of wall time (1 = keeping up).", lab, ch.get("realtime"))
        sample("drm_channel_dropped_chunks_total", "counter", "IQ chunks dropped because the decoder fell behind.", lab, ch.get("dropped"))
    for sysst in status.get("trunked", []):
        sample("drm_trunk_up", "gauge", "Trunked system decoder running (1) or restarting (0).",
               {"system": sysst.get("name"), "protocol": sysst.get("protocol")}, sysst.get("running"))
    for name, labels, value in counters.samples():
        sample(name, "counter", Counters.HELP.get(name, name), labels, value)
    for (target, ok), value in sorted(upload_totals.items()):
        sample("drm_uploads_total", "counter", "Finished uploads by target and result.",
               {"target": target, "result": "ok" if ok else "failed"}, value)
    sample("drm_upload_queue", "gauge", "Uploads waiting to be sent.", None, upload_queue)
    return "\n".join(line for lines in families.values() for line in lines) + "\n"

