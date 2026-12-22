"""Trunked systems and scan lists: validation, dsd-fme files and switches, and the runner keeping them running.
Run from server/:  python3 -m unittest test_trunking"""
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import talkgroups
import trunking
from runner import DSDRunner

T3 = {"name": "Yerevan T3", "protocol": "dmr", "device": "1", "frequency": "456.31875",
      "channel_map": [{"channel": 999, "frequency": "456.31875"}, {"channel": 36, "frequency": "455.75625M"}]}


class ConfigTests(unittest.TestCase):
    def test_clean(self):
        s = trunking.clean_system(T3)
        self.assertEqual((s["frequency"], s["mode"], s["bandwidth"], s["hangtime"], s["private_calls"], s["data_calls"]),
                         ("456.31875M", "trunk", 12, 1.0, True, False))
        self.assertEqual(s["channel_map"][1], {"channel": 36, "frequency": "455.75625M"})
        p25 = trunking.clean_system({"name": "P25", "protocol": "p25", "device": "00000002", "frequency": "851.0125M"})
        self.assertEqual(p25["channel_map"], [])
        for bad in ({**T3, "name": "a,b"}, {**T3, "protocol": "smartnet"}, {**T3, "device": "a b"}, {**T3, "device": "x" * 33},
                    {"name": "N", "protocol": "nxdn48", "frequency": "440M"},              # needs a map
                    {"name": "S", "mode": "scan", "frequency": "440M"},                     # scan needs frequencies
                    {**T3, "frequency": "2.4G"}, {**T3, "bandwidth": 10}, {**T3, "gain": "x"},
                    {**T3, "channel_map": [{"channel": "a", "frequency": "440M"}]}):
            with self.assertRaises(trunking.TrunkError, msg=str(bad)):
                trunking.clean_system(bad)

    def test_serials(self):
        k = trunking.clean_system({**T3, "device": "KRB3LPDA"})
        self.assertEqual(k["device"], "KRB3LPDA")
        devs = [{"index": 0, "name": "Generic RTL2832U OEM", "serial": "00000001"},
                {"index": 3, "name": "Generic RTL2832U OEM", "serial": "KRB3LPDA"}]
        with mock.patch.object(trunking.rtl, "list_devices", return_value=devs):
            self.assertTrue(trunking.rtl_input(k).startswith("rtl:3:456.31875M:"))       # dsd-fme takes the index
            self.assertTrue(trunking.rtl_input(trunking.clean_system(T3)).startswith("rtl:1:"))
        with mock.patch.object(trunking.rtl, "list_devices", return_value=devs[:1]):
            with self.assertRaises(LookupError):
                trunking.rtl_input(k)
        with self.assertRaises(trunking.TrunkError):                                     # same dongle twice
            trunking.clean_systems([k, {**T3, "name": "Other", "device": "KRB3LPDA"}])

    def test_devices_and_names(self):
        other = {**T3, "name": "Other", "device": "2"}
        self.assertEqual(len(trunking.clean_systems([T3, other], conventional_device=0)), 2)
        with self.assertRaisesRegex(trunking.TrunkError, "already used by the conventional channels"):
            trunking.clean_systems([T3], conventional_device=1)
        with self.assertRaisesRegex(trunking.TrunkError, "already used by Yerevan T3"):
            trunking.clean_systems([T3, {**other, "device": "1"}])
        trunking.clean_systems([T3, {**other, "device": "1", "enabled": False}])   # a switched-off system holds no dongle
        with self.assertRaisesRegex(trunking.TrunkError, "two systems"):
            trunking.clean_systems([T3, {**other, "name": "yerevan t3"}])

    def test_files_and_args(self):
        s = trunking.clean_system({**T3, "gain": 29.7, "ppm": -2, "private_calls": False, "data_calls": True, "hangtime": 2})
        self.assertEqual(trunking.rtl_input(s), "rtl:1:456.31875M:29.7:-2:12:0")
        self.assertEqual(trunking.channel_map_csv(s), "ChannelNumber(dec),frequency(Hz)\n999,456318750\n36,455756250\n")
        tgs = [{"id": 9, "name": "Fire, North", "tag": "F", "record": True}, {"id": 100, "name": "", "record": False},
               {"id": "ALL", "name": "ysf"}]
        self.assertEqual(trunking.group_csv(tgs), "DEC,Mode,Name,Tag\n9,A,Fire  North,F\n100,B,100,\n")
        self.assertEqual(trunking.decoder_args(s, "/m.csv", "/g.csv", True),
                         ["-fs", "-T", "-C", "/m.csv", "-G", "/g.csv", "-W", "-p", "-e", "-t", "2"])
        scan = trunking.clean_system({**T3, "mode": "scan", "protocol": "nxdn48"})
        self.assertEqual(trunking.decoder_args(scan, "/m.csv", None, True), ["-fi", "-Y", "-C", "/m.csv", "-t", "1"])


FAKE = textwrap.dedent("""\
    #!{python}
    import os, signal, sys, time, wave
    args = sys.argv[1:]
    with open(os.environ["FAKE_ARGV"], "a") as f:
        f.write(" ".join(args) + "\\n")
    d, log = args[args.index("-7") + 1], args[args.index("-J") + 1]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    with wave.open(os.path.join(d, "TEMP_1"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\\x01\\x00" * 12000)
    with open(log, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " DMR TGT: 00000009; SRC: 00000077; CC: 01; Group; Slot 1; \\n")
    os.rename(os.path.join(d, "TEMP_1"), os.path.join(d, stamp + "_00001_DMR_CC_1_GROUP_TGT_9_SRC_77.wav"))
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    while True:
        time.sleep(0.1)
    """)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dsdtrunk-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "dsd-fme")
        with open(fake, "w") as f:
            f.write(FAKE.format(python=sys.executable))
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        self.argv = os.path.join(self.tmp, "argv.txt")
        env = {"PATH": bindir + os.pathsep + os.environ.get("PATH", ""), "FAKE_ARGV": self.argv}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        self.sf = os.path.join(self.tmp, "settings.json")
        self.archive = os.path.join(self.tmp, "voices")

    def write_settings(self, **cfg):
        with open(self.sf + ".tmp", "w") as f:
            json.dump({"archive_dir": self.archive, "conventional_enabled": False, **cfg}, f)
        os.replace(self.sf + ".tmp", self.sf)

    def wait(self, cond, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline and not cond():
            time.sleep(0.1)
        return cond()

    def calls(self):
        out = []
        for root, _, names in os.walk(self.archive):
            for n in names:
                if n.endswith(".call.json"):
                    with open(os.path.join(root, n)) as f:
                        out.append(json.load(f))
        return out

    def argv_lines(self):
        if not os.path.exists(self.argv):
            return []
        with open(self.argv) as f:
            return f.read().splitlines()

    def test_system_runs_records_and_restarts_on_talkgroup_change(self):
        talkgroups.Lists(os.path.join(self.tmp, "talkgroups.json")).change("talkgroups", upsert=[{"id": 9, "name": "Fire"}])
        self.write_settings(trunked_systems=[T3], record_unknown_talkgroups=False)
        r = DSDRunner(self.sf, self.tmp)
        r.start()
        self.addCleanup(lambda: (r.stop(), r.trunk_thread.join(timeout=20), r.join_processing(20)))
        self.assertTrue(self.wait(lambda: self.calls()))
        line = self.argv_lines()[0]
        args = line.split()
        work = os.path.join(self.tmp, "runtime", "trunk", "Yerevan_T3")
        self.assertEqual(args[:2], ["-fs", "-T"])
        self.assertEqual(args[args.index("-C") + 1], os.path.join(work, "channel_map.csv"))
        self.assertEqual(args[args.index("-G") + 1], os.path.join(work, "group.csv"))
        self.assertIn("-W", args)
        self.assertEqual(args[args.index("-i") + 1], "rtl:1:456.31875M:0:0:12:0")
        with open(os.path.join(work, "group.csv")) as f:
            self.assertEqual(f.read(), "DEC,Mode,Name,Tag\n9,A,Fire,\n")
        c = self.calls()[0]
        self.assertEqual((c["system"], c["talkgroup"], c["frequency"], c["decoder_mode"]), ("Yerevan T3", 9, "456.31875M", "dmr_trunk"))
        self.assertTrue(self.wait(lambda: r.get_status()["mode"] == "off"))     # nothing on the conventional dongle
        self.assertEqual([t["name"] for t in r.get_status()["trunked"]], ["Yerevan T3"])
        self.assertIn("trunk:Yerevan T3", r.live_labels())
        talkgroups.Lists(os.path.join(self.tmp, "talkgroups.json")).change("talkgroups", upsert=[{"id": 100, "record": False}])
        self.assertTrue(self.wait(lambda: len(self.argv_lines()) >= 2))
        with open(os.path.join(work, "group.csv")) as f:
            self.assertIn("100,B,100,", f.read())

    def test_invalid_systems_run_nothing_and_are_logged_once(self):
        self.write_settings(trunked_systems=[T3, {**T3, "name": "Two"}])           # same dongle twice
        r = DSDRunner(self.sf, self.tmp)
        r.start()
        self.addCleanup(lambda: (r.stop(), r.trunk_thread.join(timeout=20)))
        self.assertTrue(self.wait(lambda: any("Trunked systems not started" in l for l in r.log_queue)))
        time.sleep(4.5)
        self.assertEqual(sum("Trunked systems not started" in l for l in r.log_queue), 1)
        self.assertEqual(self.argv_lines(), [])

    def test_disabled_system_does_not_run(self):
        self.write_settings(trunked_systems=[{**T3, "enabled": False}])
        r = DSDRunner(self.sf, self.tmp)
        r.start()
        self.addCleanup(lambda: (r.stop(), r.trunk_thread.join(timeout=20)))
        time.sleep(3)
        self.assertEqual((self.argv_lines(), r.get_status()["trunked"]), ([], []))


if __name__ == "__main__":
    unittest.main()
