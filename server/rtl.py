"""RTL-SDR devices: listing them through librtlsdr (the strings only, no tuner is opened for streaming) and
turning a device setting, an index or a serial, into what each program takes. rtl_sdr finds a device by any
serial itself; dsd-fme takes an index or an 8-digit numeric serial, so other serials (KerberosSDR's KRB3LPDA,
for example) are looked up here."""
import ctypes
import ctypes.util
import re

SERIAL_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")


def _library():
    name = ctypes.util.find_library("rtlsdr") or "librtlsdr.so.0"
    try:
        lib = ctypes.CDLL(name)
    except OSError:
        return None
    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    lib.rtlsdr_get_device_name.restype = ctypes.c_char_p
    lib.rtlsdr_get_device_name.argtypes = [ctypes.c_uint32]
    lib.rtlsdr_get_device_usb_strings.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
    return lib


def list_devices(lib=None):
    """[{"index", "name", "serial"}] in librtlsdr's order, the order rtl_sdr and dsd-fme number devices in."""
    lib = lib or _library()
    if lib is None:
        return []
    out = []
    for i in range(lib.rtlsdr_get_device_count()):
        bufs = [ctypes.create_string_buffer(256) for _ in range(3)]
        serial = ""
        if lib.rtlsdr_get_device_usb_strings(i, *bufs) == 0:
            serial = bufs[2].value.decode("ascii", "replace").strip()
        name = (lib.rtlsdr_get_device_name(i) or b"").decode("ascii", "replace").strip()
        out.append({"index": i, "name": name, "serial": serial})
    return out


def clean_device(value):
    """A device setting: an index (int) or a serial (str). ValueError for anything else."""
    text = str(value if value is not None else "0").strip()
    if text.isdigit():
        return int(text)
    if not SERIAL_RE.fullmatch(text):
        raise ValueError(f"RTL-SDR device {text!r}: use an index (0, 1, ...) or the dongle's serial")
    return text


def dsd_device(value, devices=None):
    """The rtl:<dev> part for dsd-fme: an index or numeric serial as given, any other serial as its index.
    LookupError when no connected dongle has that serial."""
    device = clean_device(value)
    if isinstance(device, int):
        return str(device)
    for d in (list_devices() if devices is None else devices):
        if d["serial"] == device:
            return str(d["index"])
    raise LookupError(f"no RTL-SDR with serial {device} is connected")
