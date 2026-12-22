"""Replay regression: runs the real DSDRunner on a captured IQ file (no dongle needed), inside the dsd-multi image.
  SDR_REPLAY_FILE=/cap.u8 python3 /tests/replay_test.py <scenario> [seconds]
Scenarios: four (all channels), two (446.0750M + 446.3000M disabled), idle (everything disabled), live-toggle (four -> two -> idle -> four),
squelch (live squelch on 446.0000M: no restart, gate opens/closes on real traffic, less audio forwarded), bandwidth (8 kHz channels).
Exit code 0 = all assertions passed."""
import json, os, subprocess, sys, tempfile, time
sys.path.insert(0, "/server")
from runner import DSDRunner

scenario = sys.argv[1] if len(sys.argv) > 1 else "four"
secs = int(sys.argv[2]) if len(sys.argv) > 2 else 100
FOUR = [{"frequency": "446.0000M", "decoder_mode": "dmr"}, {"frequency": "446.0750M", "decoder_mode": "dmr"},
        {"frequency": "446.2250M", "decoder_mode": "dmr"}, {"frequency": "446.3000M", "decoder_mode": "dmrplus"}]


def with_enabled(flags):
    return [({**c, "enabled": False} if not on else dict(c)) for c, on in zip(FOUR, flags)]


root = tempfile.mkdtemp(prefix="replay-")
sf = os.path.join(root, "settings.json")
cfg = json.load(open("/settings.json"))
# The scenarios check time-slice rotation, so the settings file's recording_mode (calls or slices) is not used.
cfg.update(archive_dir=os.path.join(root, "voices"), file_max_age_minutes=0.5, gain=0, recording_mode="slices")


def write(channels):
    cfg["channels"] = channels
    json.dump(cfg, open(sf, "w"))


def pids(pat):
    out = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True).stdout.split()
    return sorted(int(p) for p in out if int(p) != os.getpid())


def counts():
    return {"chains": len(pids("^csdr shift_addition_cc")), "decoders": len(pids("^(/usr/local/bin/)?dsd-fme .*tcp:127")),
            "rtl_sdr": len(pids("^rtl_sdr"))}


fails = []
def check(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + f"{name}: {got}" + ("" if ok else f" (wanted {want})"))
    if not ok:
        fails.append(name)


def wait_counts(chains, decoders, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if counts()["chains"] == chains and counts()["decoders"] == decoders:
            return True
        time.sleep(1)
    return False


if scenario == "four":
    write(FOUR)
elif scenario == "two":
    write(with_enabled([1, 0, 1, 0]))
elif scenario == "idle":
    write(with_enabled([0, 0, 0, 0]))
elif scenario == "bandwidth":
    write([{**c, "bandwidth_khz": 8} for c in FOUR])
else:
    write(FOUR)

r = DSDRunner(sf, root)
r.start()
if scenario in ("four", "two"):
    want = 4 if scenario == "four" else 2
    check("started", wait_counts(want, want), True)
    c0, d0 = pids("^csdr shift_addition_cc"), pids("dsd-fme .*tcp:127")
    time.sleep(max(1, secs - 25))
    check("csdr pids stable across file rotation", pids("^csdr shift_addition_cc"), c0)
    check("dsd-fme restarted by rotation", pids("dsd-fme .*tcp:127") != d0, True)
    check("process counts", (counts()["chains"], counts()["decoders"]), (want, want))
    check("status", sorted(r.get_status()["channels"]), sorted(c["frequency"] for c in cfg["channels"] if c.get("enabled", True)))
elif scenario == "idle":
    time.sleep(8)
    check("no processes at all", counts(), {"chains": 0, "decoders": 0, "rtl_sdr": 0})
    check("mode", r.get_status()["mode"], "idle")
elif scenario == "bandwidth":
    check("started with 8 kHz filters", wait_counts(4, 4), True)
    time.sleep(max(1, secs - 25))
    check("bandwidth reported", sorted({c["bandwidth_khz"] for c in r.get_status()["channels"].values()}), [8])
elif scenario == "squelch":
    check("started", wait_counts(4, 4), True)
    time.sleep(15)
    st = r.get_status()["channels"]
    lv = st["446.0000M"]["level_db"]; nf = st["446.0000M"]["noise_db"]
    print("levels:", {f: (c["level_db"], c["noise_db"]) for f, c in st.items()})
    check("level meter reports", lv is not None and nf is not None, True)
    c0 = pids("^csdr shift_addition_cc")
    thr = round(nf + 8, 1)
    write([{**c, "squelch_db": thr} if c["frequency"] == "446.0000M" else c for c in FOUR])      # live change
    t0 = time.time(); seen = {"446.0000M": set(), "446.2250M": set()}
    while time.time() - t0 < max(30, secs - 25):
        for f in seen:
            seen[f].add(r.get_status()["channels"][f]["gate_open"])
        time.sleep(0.3)
    check("squelch applied live (no restart)", pids("^csdr shift_addition_cc"), c0)
    check("squelch_db in status", r.get_status()["channels"]["446.0000M"]["squelch_db"], thr)
    check("squelched channel gate opened AND closed", seen["446.0000M"], {True, False})
    check("unsquelched channel always open", seen["446.2250M"], {True})
    st = r.get_status()["channels"]
    check("squelched channel forwarded less audio", st["446.0000M"]["realtime"] < st["446.2250M"]["realtime"] * 0.9, True)
    write(FOUR)                                                                                    # squelch off again, live
    time.sleep(3)
    check("squelch removed live", r.get_status()["channels"]["446.0000M"]["squelch_db"], None)
    check("still no restart", pids("^csdr shift_addition_cc"), c0)
else:  # live-toggle
    check("four", wait_counts(4, 4), True)
    write(with_enabled([1, 0, 1, 0])); check("two after toggle", wait_counts(2, 2), True)
    write(with_enabled([0, 0, 0, 0])); check("idle after toggle", wait_counts(0, 0), True)
    check("idle: no rtl_sdr process", counts()["rtl_sdr"], 0)
    write(FOUR); check("four again", wait_counts(4, 4), True)

r.stop(); r.monitor_thread.join(timeout=40); r.join_processing(30)
time.sleep(1)
check("everything stopped", counts(), {"chains": 0, "decoders": 0, "rtl_sdr": 0})
leftovers = [f for _, _, fs in os.walk(root) for f in fs if f.endswith(".tmp")]
check("no leftover .tmp", leftovers, [])
files = sorted(f for _, _, fs in os.walk(os.path.join(root, "voices")) for f in fs) if os.path.isdir(os.path.join(root, "voices")) else []
freqs = sorted({f.split("-")[1] for f in files})
print("output files:", len(files), "frequencies:", freqs)
if scenario == "two":
    check("no files for disabled channels", [f for f in freqs if f in ("446.0750M", "446.3000M")], [])
errs = [l for l in r.log_queue if l.startswith("[error]")]
check("no [error] log lines", errs, [])
print("RESULT:", "FAILED " + str(fails) if fails else "ALL PASSED")
sys.exit(1 if fails else 0)
