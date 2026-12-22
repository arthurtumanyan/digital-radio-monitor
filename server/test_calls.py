"""Per-call recording: dsd-fme file names and event log lines, and the runner archiving calls.
Run from server/:  python3 -m unittest test_calls"""
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import unittest
import wave

import calls
import talkgroups
from runner import DSDRunner, DECODER_MODES

# Event log lines as dsd-fme 587181f writes them (watchdog_event_current + write_event_to_log_file).
DMR_LINE = ("2026-12-21 10:59:20 DMR TGT: 00000009; SRC: 02501234; CC: 01; ENC; ALG: 21; KID: 01; Emergency; "
            "Group; TName: Fire; Mode: A; Slot 2; ")
P25_LINE = "2026-12-21 11:00:05 P25p1 TGT: 00000100; SRC: 00012345; NAC: 293; ENC; ALG: 84; KID: 0001; Group; "
NXDN_LINE = "2026-12-21 11:01:00 NXDN TGT: 00000002; SRC: 00000101; RAN: 01; Private; "
YSF_LINE = "2026-12-21 11:02:00 YSF TGT: ALL        SRC: UN1ABC     "
DPMR_LINE = "2026-12-21 11:03:00 dPMR CC: 01; TGT: 12345; SRC: 67890; Scrambler Enc; "


def write_wav(path, seconds, rate=8000):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(seconds * rate))


def load(path):
    with open(path) as f:
        return json.load(f)


def epoch(text):
    return int(time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S")))


class ParseTests(unittest.TestCase):
    def test_call_file_name(self):
        info = calls.parse_call_filename("20261221_105920_01234_DMR_CC_1_GROUP_TGT_9_SRC_2501234.wav")
        self.assertEqual(info["talkgroup"], 9)
        self.assertEqual(info["source"], 2501234)
        self.assertEqual(info["system_id"], "DMR_CC_1")
        self.assertEqual(info["call_type"], "group")
        self.assertEqual(info["time"], epoch("2026-12-21 10:59:20"))

    def test_call_file_name_without_system_or_kind(self):
        info = calls.parse_call_filename("20261221_105920_01234___TGT_0_SRC_0.wav")
        self.assertEqual((info["system_id"], info["call_type"], info["talkgroup"]), ("", None, 0))

    def test_string_ids_and_other_names(self):
        info = calls.parse_call_filename("20261221_110200_00007_YSF__TGT_ALL_SRC_UN1ABC.wav")
        self.assertEqual((info["talkgroup"], info["source"]), ("ALL", "UN1ABC"))
        self.assertIsNone(calls.parse_call_filename("TEMP_20261221_105920_04D2"))
        self.assertIsNone(calls.parse_call_filename("events.log"))

    def test_dmr_event(self):
        ev = calls.parse_event_line(DMR_LINE)
        self.assertEqual(ev["protocol"], "DMR")
        self.assertEqual((ev["talkgroup"], ev["source"], ev["slot"], ev["color_code"]), (9, 2501234, 2, 1))
        self.assertTrue(ev["encrypted"] and ev["emergency"])
        self.assertEqual((ev["algorithm"], ev["key_id"], ev["call_type"], ev["talkgroup_name"]), ("21", "01", "group", "Fire"))

    def test_call_frequency(self):
        # dsd-fme builds that log it add the frequency of each call when trunking or scanning
        ev = calls.parse_event_line(DMR_LINE.replace("Slot 2;", "Freq: 322.800000 MHz; Slot 2;"))
        self.assertEqual((ev["frequency"], ev["talkgroup"], ev["slot"]), ("322.8000M", 9, 2))
        self.assertIsNone(calls.parse_event_line(DMR_LINE)["frequency"])

    def test_p25_nxdn_ysf_dpmr_events(self):
        p25 = calls.parse_event_line(P25_LINE)
        self.assertEqual((p25["protocol"], p25["talkgroup"], p25["nac"], p25["slot"]), ("P25p1", 100, "293", None))
        self.assertTrue(p25["encrypted"])
        self.assertFalse(p25["emergency"])
        nxdn = calls.parse_event_line(NXDN_LINE)
        self.assertEqual((nxdn["ran"], nxdn["call_type"], nxdn["encrypted"]), (1, "private", False))
        ysf = calls.parse_event_line(YSF_LINE)
        self.assertEqual((ysf["talkgroup"], ysf["source"]), ("ALL", "UN1ABC"))
        dpmr = calls.parse_event_line(DPMR_LINE)
        self.assertEqual((dpmr["protocol"], dpmr["talkgroup"], dpmr["source"], dpmr["encrypted"]), ("dPMR", 12345, 67890, True))

    def test_non_call_lines(self):
        self.assertIsNone(calls.parse_event_line("2026-12-21 10:59:00 DSD-FME Started and Event History Initialized; "))
        self.assertIsNone(calls.parse_event_line(" Talker Alias: N0CALL "))


class EventLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "events.log")

    def test_follows_appends_aliases_and_truncation(self):
        log = calls.EventLog(self.path)
        with open(self.path, "w") as f:
            f.write(DMR_LINE + "\n Talker Alias: N0CALL \n GPS: 40.18, 44.51 \n" + NXDN_LINE[:20])
        log.poll()
        self.assertEqual(len(log.events), 1)
        self.assertEqual((log.events[0]["talker_alias"], log.events[0]["gps"]), ("N0CALL", "40.18, 44.51"))
        with open(self.path, "a") as f:
            f.write(NXDN_LINE[20:] + "\n")
        log.poll()
        self.assertEqual(len(log.events), 2)              # the line split across two polls is read once, whole
        open(self.path, "w").close()
        with open(self.path, "w") as f:
            f.write(P25_LINE + "\n")
        log.poll()
        self.assertEqual(log.events[-1]["talkgroup"], 100)

    def test_claim_matches_ids_and_time_once(self):
        log = calls.EventLog(self.path)
        with open(self.path, "w") as f:
            f.write(DMR_LINE + "\n" + DMR_LINE.replace("10:59:20", "11:30:00").replace("ALG: 21", "ALG: 22") + "\n")
        log.poll()
        end = epoch("2026-12-21 10:59:21")
        ev = log.claim(9, 2501234, end)
        self.assertEqual(ev["algorithm"], "21")           # the line near the call's end, not the newest one
        self.assertIsNone(log.claim(9, 2501234, end))     # each line goes to one call
        self.assertIsNone(log.claim(9, 777, end))


class FileHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_wav_seconds_and_split(self):
        p = os.path.join(self.tmp, "c.wav")
        write_wav(p, 25)
        self.assertAlmostEqual(calls.wav_seconds(p), 25.0)
        parts = calls.split_wav(p, 10)
        self.assertEqual([(round(o), round(s)) for _, o, s in parts], [(0, 10), (10, 10), (20, 5)])
        self.assertFalse(os.path.exists(p))
        self.assertAlmostEqual(sum(calls.wav_seconds(x) for x, _, _ in parts), 25.0)
        short = os.path.join(self.tmp, "s.wav")
        write_wav(short, 3)
        self.assertEqual(calls.split_wav(short, 10), [(short, 0.0, 3.0)])
        self.assertEqual(calls.wav_seconds(os.path.join(self.tmp, "missing.wav")), 0.0)

    def test_newest_temp(self):
        self.assertIsNone(calls.newest_temp(self.tmp))
        a, b = os.path.join(self.tmp, "TEMP_a"), os.path.join(self.tmp, "TEMP_b")
        for p in (a, b):
            write_wav(p, 0.1)
        os.utime(a, (time.time() - 10, time.time() - 10))
        write_wav(os.path.join(self.tmp, "20261221_105920_1_DMR__TGT_1_SRC_2.wav"), 0.1)
        self.assertEqual(calls.newest_temp(self.tmp), b)
        self.assertIsNone(calls.newest_temp(os.path.join(self.tmp, "nope")))


FAKE_DSD = textwrap.dedent("""\
    #!{python}
    # Stands in for dsd-fme -P -7 <dir> -J <log>: one finished encrypted call, a short one, then a call that is
    # still open when SIGTERM arrives (closed with an empty event, as dsd-fme does on exit).
    import os, signal, sys, time, wave
    args = sys.argv[1:]
    d, log = args[args.index("-7") + 1], args[args.index("-J") + 1]
    assert "-P" in args and args.index("-7") < args.index("-P")
    def wav(path, seconds):
        with wave.open(path, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\\x01\\x00" * int(seconds * 8000))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    wav(os.path.join(d, "TEMP_1"), 1.5)
    with open(log, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " {line} Slot 2; \\n Talker Alias: N0CALL \\n")
    os.rename(os.path.join(d, "TEMP_1"), os.path.join(d, stamp + "_00001_DMR_CC_1_GROUP_TGT_9_SRC_2501234.wav"))
    wav(os.path.join(d, "TEMP_2"), 0.3)
    os.rename(os.path.join(d, "TEMP_2"), os.path.join(d, stamp + "_00002_DMR_CC_1_GROUP_TGT_9_SRC_77.wav"))
    wav(os.path.join(d, "TEMP_3"), 2.0)
    wav(os.path.join(d, "TEMP_4"), 0)
    def bye(*_):
        os.rename(os.path.join(d, "TEMP_3"), os.path.join(d, stamp + "_00003____TGT_0_SRC_0.wav"))
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    while True:
        time.sleep(0.1)
    """)


class RunnerCallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dsdcalls-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "dsd-fme")
        self.write_fake(fake, DMR_LINE[20:DMR_LINE.index("Slot")].strip())
        path = os.environ.get("PATH", "")
        os.environ["PATH"] = bindir + os.pathsep + path
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        self.archive = os.path.join(self.tmp, "voices")

    @staticmethod
    def write_fake(fake, line):
        with open(fake, "w") as f:
            f.write(FAKE_DSD.format(python=sys.executable, line=line))
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)

    def runner(self, **extra):
        sf = os.path.join(self.tmp, "settings.json")
        cfg = {"archive_dir": self.archive, "recording_mode": "calls", "min_call_seconds": 1.0}
        cfg.update(extra)
        with open(sf, "w") as f:
            json.dump(cfg, f)
        return DSDRunner(sf, self.tmp)

    def record(self, r, wait_for):
        deadline = time.time() + 15

        def keep_going():
            return time.time() < deadline and not wait_for()
        result = r._record_calls("446.2250M", "446.2250M", DECODER_MODES["dmr"], "dmr", "tcp:127.0.0.1:1", keep_going)
        r.join_processing(30)
        return result

    def archived(self, ext):
        out = []
        for root, _, names in os.walk(self.archive):
            out += [os.path.join(root, n) for n in names if n.endswith(ext)]
        return sorted(out)

    def test_calls_are_archived_with_metadata(self):
        r = self.runner()
        seen_live = []

        def done():
            live = r.current_wav("446.2250M")
            if live:
                seen_live.append(os.path.basename(live))
            return len(self.archived(".call.json")) >= 1

        self.assertEqual(self.record(r, done), "stopped")
        metas = [load(p) for p in self.archived(".call.json")]
        by_tg = {m["talkgroup"]: m for m in metas}
        self.assertEqual(set(by_tg), {9, 0})              # the 0.3 s call is under min_call_seconds
        self.assertTrue(any("Dropped a short call" in l for l in r.log_queue))
        m = by_tg[9]
        self.assertEqual((m["source"], m["slot"], m["color_code"], m["protocol"]), (2501234, 2, 1, "DMR"))
        self.assertTrue(m["encrypted"] and m["emergency"] and m["event_matched"])
        self.assertEqual((m["talker_alias"], m["decoder_mode"], m["frequency"]), ("N0CALL", "dmr", "446.2250M"))
        self.assertAlmostEqual(m["duration"], 1.5)
        self.assertFalse(by_tg[0]["event_matched"])
        for p in self.archived(".call.json"):
            audio = p[:-len(".call.json")]
            self.assertTrue(os.path.isfile(audio))
            self.assertRegex(os.path.basename(audio), r"^voice-446\.2250M-dmr-8K-\d+-\d+-(9_2501234|0_0)\.(mp3|wav)$")
        self.assertTrue(seen_live and all(n.startswith("TEMP_") for n in seen_live))
        self.assertIsNone(r.current_wav("446.2250M"))
        self.assertEqual(os.listdir(r._call_dir("446.2250M")), ["events.log"])   # empty TEMP_ file removed

    def test_scanned_call_takes_its_own_frequency(self):
        line = DMR_LINE[20:DMR_LINE.index("Slot")].strip() + " Freq: 322.800000 MHz;"
        self.write_fake(os.path.join(self.tmp, "bin", "dsd-fme"), line)
        r = self.runner()
        self.record(r, lambda: any(load(p)["talkgroup"] == 9 for p in self.archived(".call.json")))
        m = next(load(p) for p in self.archived(".call.json") if load(p)["talkgroup"] == 9)
        self.assertEqual(m["frequency"], "322.8000M")
        self.assertTrue(any(os.path.basename(p).startswith("voice-322.8000M-") for p in self.archived(".call.json")))

    def test_encrypted_calls_can_be_dropped(self):
        r = self.runner(keep_encrypted_calls=False)
        call_dir = r._call_dir("446.2250M")
        self.record(r, lambda: os.path.isdir(call_dir) and not any("TGT_9" in n for n in os.listdir(call_dir))
                    and any(n.startswith("TEMP_3") for n in os.listdir(call_dir)))
        tgs = [load(p)["talkgroup"] for p in self.archived(".call.json")]
        self.assertEqual(tgs, [0])
        self.assertTrue(any("Discarded encrypted call (TG 9 from 2501234" in l for l in r.log_queue))

    def test_talkgroups_set_not_to_record_are_dropped(self):
        talkgroups.Lists(os.path.join(self.tmp, "talkgroups.json")).change(
            "talkgroups", upsert=[{"id": 9, "name": "Fire", "record": False}])
        r = self.runner()
        self.record(r, lambda: any("Not recorded: TG 9" in l for l in r.log_queue) and self.archived(".call.json"))
        self.assertEqual([load(p)["talkgroup"] for p in self.archived(".call.json")], [0])

    def test_unknown_talkgroups_can_be_dropped(self):
        talkgroups.Lists(os.path.join(self.tmp, "talkgroups.json")).change("talkgroups", upsert=[{"id": 9}])
        r = self.runner(record_unknown_talkgroups=False)
        self.record(r, lambda: any("Not recorded: TG 0" in l for l in r.log_queue))
        self.assertEqual([load(p)["talkgroup"] for p in self.archived(".call.json")], [9])

    def test_long_calls_are_split(self):
        r = self.runner(max_call_seconds=1.0)
        self.record(r, lambda: len(self.archived(".call.json")) >= 2)
        parts = sorted((m["talkgroup"], m.get("part"), m.get("parts")) for m in
                       (load(p) for p in self.archived(".call.json")))
        self.assertIn((9, 1, 2), parts)
        self.assertIn((9, 2, 2), parts)

    def test_single_channel_mode_records_calls(self):
        r = self.runner(frequency="446.2250M", decoder_mode="dmr", channels=[])
        r.start()
        deadline = time.time() + 20
        while time.time() < deadline and not self.archived(".call.json"):
            time.sleep(0.1)
        r.stop()
        r.monitor_thread.join(timeout=10)
        r.join_processing(30)
        tgs = {load(p)["talkgroup"] for p in self.archived(".call.json")}
        self.assertIn(9, tgs)
        self.assertTrue(any("-i rtl:0:446.2250M" in l and " -P " in l for l in r.log_queue))

    def test_recording_mode_change_restarts_decoder(self):
        old = {"recording_mode": "calls", "frequency": "446.2250M"}
        self.assertTrue(DSDRunner._radio_changed(old, dict(old, recording_mode="slices")))
        self.assertFalse(DSDRunner._radio_changed(old, dict(old, min_call_seconds=3)))
        self.assertNotEqual(DSDRunner._multi_cfg(old), DSDRunner._multi_cfg(dict(old, recording_mode="slices")))

    def test_missing_decoder(self):
        os.environ["PATH"] = os.path.join(self.tmp, "nothing")
        r = self.runner()
        self.assertEqual(r._record_calls("446.2250M", "446.2250M", DECODER_MODES["dmr"], "dmr", "x", lambda: True),
                         "crashed")
        self.assertTrue(any("dsd-fme binary not found" in l for l in r.log_queue))


if __name__ == "__main__":
    unittest.main()
