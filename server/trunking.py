"""Trunked systems and scan lists, each on an RTL-SDR of its own.

dsd-fme follows a trunked system itself when it reads the dongle directly (-i rtl:...): it decodes the control
channel and retunes the dongle to every voice grant (-T), using a channel map (-C) where the protocol needs one and
a talkgroup list (-G) to name, allow or lock out talkgroups. In scan mode (-Y) it steps through the channel map's
frequencies and stops on a frame sync, a scanner for conventional channels that do not fit in one capture. A system
is {"name", "enabled", "mode": "trunk|scan", "protocol", "device", "frequency", "gain", "ppm", "bandwidth",
"squelch", "hangtime", "private_calls", "data_calls", "channel_map": [{"channel", "frequency"}]}."""
import re
import rtl

from channelizer import canonical_freq

PROTOCOLS = {
    "dmr": {"label": "DMR Tier III / Capacity Plus / Connect Plus / Hytera XPT", "flags": ["-fs"], "map": "recommended"},
    "p25": {"label": "P25 Phase 1 and 2", "flags": ["-ft"], "map": "no"},
    "nxdn48": {"label": "NXDN48 (Type-C / Type-D)", "flags": ["-fi"], "map": "required"},
    "nxdn96": {"label": "NXDN96 (Type-C / Type-D)", "flags": ["-fn"], "map": "required"},
    "edacs": {"label": "EDACS / ProVoice standard", "flags": ["-fh"], "map": "required"},
    "edacs_ea": {"label": "EDACS / ProVoice extended addressing", "flags": ["-fH"], "map": "required"},
}
MODES = ("trunk", "scan")
RTL_BANDWIDTHS_KHZ = (4, 6, 8, 12, 16, 24)


class TrunkError(ValueError):
    pass


def freq_hz(freq):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kKmMgG]?)", str(freq).strip())
    if not m:
        raise TrunkError(f"{freq!r} is not a frequency")
    scale = {"": 1, "k": 1e3, "K": 1e3, "m": 1e6, "M": 1e6, "g": 1e9, "G": 1e9}[m.group(2)]
    hz = int(round(float(m.group(1)) * scale))
    if not 24_000_000 <= hz <= 1_766_000_000:
        raise TrunkError(f"{freq} is outside the RTL-SDR range (24-1766 MHz)")
    return hz


def clean_system(raw):
    if not isinstance(raw, dict):
        raise TrunkError("a trunked system must be an object")
    name = re.sub(r"\s+", " ", str(raw.get("name", ""))).strip()[:40]
    if not name or not re.fullmatch(r"[\w .\-]+", name):
        raise TrunkError(f"system name {name!r}: use letters, digits, spaces, dots and dashes")
    mode = str(raw.get("mode", "trunk")).strip().lower()
    if mode not in MODES:
        raise TrunkError(f"{name}: mode must be trunk or scan")
    proto = str(raw.get("protocol", "dmr")).strip().lower()
    if proto not in PROTOCOLS:
        raise TrunkError(f"{name}: unknown protocol {proto!r} (one of {', '.join(PROTOCOLS)})")
    try:
        device = str(rtl.clean_device(raw.get("device", "0")))
    except ValueError as e:
        raise TrunkError(f"{name}: {e}") from None
    cmap = []
    for row in raw.get("channel_map") or []:
        try:
            ch = int(str(row.get("channel")).strip())
        except (TypeError, ValueError, AttributeError):
            raise TrunkError(f"{name}: channel map rows need a channel number") from None
        cmap.append({"channel": ch, "frequency": canonical_freq(row.get("frequency", ""))})
        freq_hz(cmap[-1]["frequency"])
    if mode == "scan" and not cmap:
        raise TrunkError(f"{name}: a scan list needs frequencies in its channel map")
    if mode == "trunk" and PROTOCOLS[proto]["map"] == "required" and not cmap:
        raise TrunkError(f"{name}: {PROTOCOLS[proto]['label']} trunking needs a channel map")
    freq = canonical_freq(raw.get("frequency") or (cmap[0]["frequency"] if cmap else ""))
    if not freq:
        raise TrunkError(f"{name}: the control channel frequency is missing")
    freq_hz(freq)

    def number(key, default, cast=float, lo=None, hi=None):
        v = raw.get(key, default)
        try:
            v = cast(default if v in (None, "") else v)
        except (TypeError, ValueError):
            raise TrunkError(f"{name}: {key} must be a number") from None
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            raise TrunkError(f"{name}: {key} must be between {lo} and {hi}")
        return v

    bw = number("bandwidth", 12, int)
    if bw not in RTL_BANDWIDTHS_KHZ:
        raise TrunkError(f"{name}: bandwidth must be one of {', '.join(map(str, RTL_BANDWIDTHS_KHZ))} kHz")
    return {
        "name": name, "enabled": raw.get("enabled", True) is not False, "mode": mode, "protocol": proto,
        "device": device, "frequency": freq, "gain": number("gain", 0, float, 0, 60),
        "ppm": number("ppm", 0, int, -200, 200), "bandwidth": bw, "squelch": number("squelch", 0, int, 0, 100),
        "hangtime": number("hangtime", 1, float, 0, 30),
        "private_calls": raw.get("private_calls", True) is not False, "data_calls": raw.get("data_calls") is True,
        "channel_map": cmap,
    }


def clean_systems(value, conventional_device=None):
    """Validated list; names must differ, and no two receivers (systems or the conventional capture) share a
    dongle."""
    if not isinstance(value, list):
        raise TrunkError("trunked_systems must be a list")
    out = [clean_system(s) for s in value]
    names, devices = set(), {}
    if conventional_device is not None:
        devices[str(conventional_device)] = "the conventional channels"
    for s in out:
        if s["name"].lower() in names:
            raise TrunkError(f"two systems are named {s['name']}")
        names.add(s["name"].lower())
        if s["enabled"]:
            if s["device"] in devices:
                raise TrunkError(f"{s['name']}: RTL-SDR {s['device']} is already used by {devices[s['device']]}")
            devices[s["device"]] = s["name"]
    return out


def rtl_input(s):
    """dsd-fme input string rtl:dev:freq:gain:ppm:bw:sq (gain 0 = automatic). LookupError when the system's dongle,
    given by a serial dsd-fme cannot take, is not connected."""
    gain = f"{s['gain']:g}"
    return f"rtl:{rtl.dsd_device(s['device'])}:{s['frequency']}:{gain}:{s['ppm']}:{s['bandwidth']}:{s['squelch']}"


def channel_map_csv(s):
    """dsd-fme channel map; it skips the first line."""
    lines = ["ChannelNumber(dec),frequency(Hz)"]
    lines += [f"{row['channel']},{freq_hz(row['frequency'])}" for row in s["channel_map"]]
    return "\n".join(lines) + "\n"


def group_csv(talkgroups):
    """dsd-fme group list from the talkgroup list: A follows and records, B locks the talkgroup out."""
    clean = lambda v: re.sub(r"[,\r\n]", " ", str(v or "")).strip()[:50]
    lines = ["DEC,Mode,Name,Tag"]
    for t in talkgroups:
        if isinstance(t["id"], int):
            lines.append(f"{t['id']},{'A' if t.get('record', True) else 'B'},{clean(t.get('name')) or t['id']},{clean(t.get('tag'))}")
    return "\n".join(lines) + "\n"


def decoder_args(s, map_path, group_path, allow_list_only):
    """dsd-fme switches for a system, besides input and output. map_path / group_path are None when not written."""
    args = list(PROTOCOLS[s["protocol"]]["flags"])
    args.append("-T" if s["mode"] == "trunk" else "-Y")
    if map_path:
        args += ["-C", map_path]
    if group_path:
        args += ["-G", group_path]
        if allow_list_only and s["mode"] == "trunk":
            args.append("-W")
    if s["mode"] == "trunk" and not s["private_calls"]:
        args.append("-p")
    if s["mode"] == "trunk" and s["data_calls"]:
        args.append("-e")
    args += ["-t", f"{s['hangtime']:g}"]
    return args
