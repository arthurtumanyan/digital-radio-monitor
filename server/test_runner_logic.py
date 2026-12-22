"""Runner decision-logic tests that need no SDR hardware or decoder binaries.
Run from server/:  python3 -m unittest test_runner_logic"""
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import runner as runner_mod
from runner import DSDRunner


def make_runner(channels, **extra):
    tmp = tempfile.mkdtemp(prefix="dsdrun-")
    sf = os.path.join(tmp, "settings.json")
    cfg = {"frequency": "446.2250M", "decoder_mode": "dmr", "gain": 0, "archive_dir": os.path.join(tmp, "v"), "channels": channels}
    cfg.update(extra)
    with open(sf, "w") as f:
        json.dump(cfg, f)
    return DSDRunner(sf, tmp), tmp, sf


class WatchdogTests(unittest.TestCase):
    def test_behind(self):
        many = runner_mod.STALL_DROPS_PER_MIN + 1
        lag, stuck = DSDRunner._behind({}, {"a": 8000, "b": 5000}, {"a": 0, "b": 0}, warm=False)
        self.assertEqual((lag, stuck), ({"a": 0, "b": 0}, []))                        # start-up drops are ignored
        lag, stuck = DSDRunner._behind(lag, {"a": 8000 + many, "b": 5010}, {"a": 8000, "b": 5000}, warm=True)
        self.assertEqual((lag, stuck), ({"a": 1, "b": 0}, []))
        lag2, stuck = DSDRunner._behind(lag, {"a": 8000 + 2 * many, "b": 5020}, {"a": 8000 + many, "b": 5010}, warm=True)
        self.assertEqual(stuck, ["a"])                                                 # two minutes in a row
        lag3, stuck = DSDRunner._behind(lag, {"a": 8000 + many + 5, "b": 5020}, {"a": 8000 + many, "b": 5010}, warm=True)
        self.assertEqual((lag3["a"], stuck), (0, []))                                  # it caught up


class RunnerLogicTests(unittest.TestCase):
    def setUp(self):
        self._sleep = time.sleep
        patcher = mock.patch.object(runner_mod.time, "sleep", lambda s: self._sleep(min(s, 0.05)))
        patcher.start(); self.addCleanup(patcher.stop)

    def run_until(self, r, condition, timeout=10):
        """Start the runner, wait (polling, not a fixed sleep) until `condition()` holds, then stop it."""
        r.start()
        deadline = time.time() + timeout
        while time.time() < deadline and not condition():
            self._sleep(0.05)
        r.stop(); r.monitor_thread.join(timeout=5)

    def test_all_disabled_runs_nothing(self):
        r, tmp, _ = make_runner([{"frequency": "446.0000M", "enabled": False}, {"frequency": "446.3000M", "enabled": False}])
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(runner_mod, "ChannelFeed") as feed, mock.patch.object(runner_mod, "SdrSource") as src, \
                mock.patch.object(runner_mod.subprocess, "Popen") as popen:
            self.run_until(r, lambda: r.get_status()["mode"] == "idle")
        feed.assert_not_called(); src.assert_not_called(); popen.assert_not_called()    # no csdr, no rtl_sdr, no dsd-fme
        self.assertEqual(r.get_status()["mode"], "idle")
        self.assertTrue(any("All channels are disabled" in l for l in r.log_queue))

    def test_missing_binaries_falls_back_to_first_enabled_channel(self):
        r, tmp, _ = make_runner([{"frequency": "446.0000M", "enabled": False},
                                 {"frequency": "446.2250M", "decoder_mode": "dpmr"}])
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(runner_mod, "missing_binaries", return_value=["csdr"]), \
                mock.patch.object(runner_mod.shutil, "which", return_value="/usr/bin/dsd-fme"), \
                mock.patch.object(runner_mod.subprocess, "Popen") as popen:
            popen.return_value.poll.return_value = None
            popen.return_value.stdout = io.StringIO('')
            popen.return_value.returncode = None
            self.run_until(r, lambda: popen.call_args_list)
        logs = "\n".join(r.log_queue)
        self.assertIn("Multi-channel needs csdr", logs)
        self.assertIn("Single-channel fallback active", logs)
        cmd = popen.call_args_list[0][0][0]
        self.assertIn("rtl:0:446.2250M:0:0:12:0", cmd)                  # first ENABLED channel, not the disabled 446.0000M
        self.assertIn("-fm", cmd)                                       # its own decoder mode (dPMR), not the global one

    def test_invalid_config_falls_back_instead_of_crashing(self):
        r, tmp, _ = make_runner([{"frequency": "446.0000M"}, {"frequency": "400M"}])      # span too wide (hand-edited file)
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(runner_mod.shutil, "which", return_value=None):
            self.run_until(r, lambda: any("Single-channel fallback active" in l for l in r.log_queue))
        logs = "\n".join(r.log_queue)
        self.assertIn("Invalid channels config", logs)
        self.assertIn("Single-channel fallback active", logs)

    def test_settings_read_survives_partial_write(self):
        r, tmp, sf = make_runner([])
        self.addCleanup(shutil.rmtree, tmp, True)
        good = r.get_settings()
        self.assertEqual(good["frequency"], "446.2250M")
        with open(sf, "w") as f:
            f.write('{"frequency": "32')                                # web server mid-write
        self.assertEqual(r.get_settings()["frequency"], "446.2250M")   # last good copy, not {}

    def test_squelch_changes_are_live_but_other_changes_restart(self):
        base = {"channels": [{"frequency": "446.0000M"}], "gain": 0, "ppm": 0, "device_index": 0}
        sq = {**base, "channels": [{"frequency": "446.0000M", "squelch_db": -40}]}
        bw = {**base, "channels": [{"frequency": "446.0000M", "bandwidth_khz": 8}]}
        self.assertEqual(DSDRunner._multi_cfg(base), DSDRunner._multi_cfg(sq))       # squelch only -> no restart
        self.assertNotEqual(DSDRunner._multi_cfg(base), DSDRunner._multi_cfg(bw))    # bandwidth -> restart
        self.assertNotEqual(DSDRunner._multi_cfg(base), DSDRunner._multi_cfg({**base, "gain": 20}))

    def test_apply_squelch_updates_running_feeds(self):
        r, tmp, _ = make_runner([])
        self.addCleanup(shutil.rmtree, tmp, True)
        feeds = []
        for freq in ("446.0000M", "446.2250M"):
            f = mock.Mock(); f.ch = {"freq": freq, "squelch_db": None}
            f.set_squelch.side_effect = lambda v, f=f: f.ch.__setitem__("squelch_db", v)
            feeds.append(f)
        r._apply_squelch(feeds, [{"frequency": "446.0", "squelch_db": -38}, {"frequency": "446.2250M"}])
        feeds[0].set_squelch.assert_called_once_with(-38.0)
        feeds[1].set_squelch.assert_not_called()                                      # unchanged (None -> None)
        r._apply_squelch(feeds, "garbage")                                            # invalid config: ignored, no crash

    def test_small_recordings_discarded_only_when_configured(self):
        for min_kb, expect_kept in ((0, True), (10, False), (1, True)):
            r, tmp, _ = make_runner([], min_recording_kb=min_kb)
            self.addCleanup(shutil.rmtree, tmp, True)
            wav = os.path.join(tmp, "v", "voice-446.0000M-dmr-48K-1.wav")
            os.makedirs(os.path.dirname(wav), exist_ok=True)
            open(wav, "wb").write(b"RIFF" + bytes(2000))

            def fake_ffmpeg(cmd, **kw):                                               # writes a 5 KB "mp3"
                open(cmd[-1], "wb").write(bytes(5 * 1024))
                return mock.Mock(returncode=0, stderr="")
            with mock.patch.object(runner_mod.subprocess, "run", side_effect=fake_ffmpeg):
                r._process_wav(wav, 1792489708, 1792489768, os.path.join(tmp, "v"), "voice-446.0000M-dmr-48K")
            mp3 = [f for _, _, fs in os.walk(os.path.join(tmp, "v")) for f in fs if f.endswith(".mp3")]
            self.assertEqual(bool(mp3), expect_kept, f"min_recording_kb={min_kb}")

    def test_file_limits_parsing(self):
        self.assertEqual(DSDRunner._file_limits({"file_size_limit_mb": "7", "file_max_age_minutes": 0}), (7.0, 0.0))
        self.assertEqual(DSDRunner._file_limits({"file_size_limit_mb": None}), (5.0, 15.0))
        self.assertEqual(DSDRunner._file_limits({}), (5.0, 15.0))


if __name__ == "__main__":
    unittest.main()
