"""Prometheus text for /metrics. Run from server/:  python3 -m unittest test_metrics"""
import unittest

import metrics

STATUS = {
    "mode": "multi",
    "channels": [
        {"frequency": "446.0000M", "decoder_mode": "dmr", "state": "running", "level_db": -42.5, "noise_db": -80.0,
         "gate_open": True, "realtime": 1.002, "dropped": 3},
        {"frequency": "446.1000M", "decoder_mode": "dmr", "state": "running", "level_db": -60.0, "noise_db": -81.0,
         "gate_open": False, "realtime": 0.99, "dropped": 0},
        {"frequency": "446.2000M", "decoder_mode": "dmr", "state": "disabled"},
    ],
    "trunked": [{"name": "City \"North\"", "protocol": "dmr", "running": False}],
}


class MetricsTests(unittest.TestCase):
    def test_render(self):
        c = metrics.Counters()
        c.inc("drm_calls_total", {"system": "conventional"})
        c.inc("drm_calls_total", {"system": "conventional"})
        c.inc("drm_call_seconds_total", {"system": "conventional"}, 2.5)
        c.inc("drm_alerts_total", {"rule": "fire"})
        text = metrics.render(c, STATUS, {("Rdio Scanner (1)", True): 4, ("Rdio Scanner (1)", False): 1}, 2, 1700000000.0)
        lines = text.splitlines()
        self.assertIn('drm_channel_up{decoder_mode="dmr",frequency="446.0000M"} 1', lines)
        self.assertIn('drm_channel_up{decoder_mode="dmr",frequency="446.2000M"} 0', lines)
        self.assertIn('drm_channel_level_db{decoder_mode="dmr",frequency="446.0000M"} -42.5', lines)
        self.assertFalse(any(l.startswith("drm_channel_level_db") and "446.2000M" in l for l in lines))   # no value, no sample
        self.assertIn('drm_trunk_up{protocol="dmr",system="City \\"North\\""} 0', lines)
        self.assertIn('drm_calls_total{system="conventional"} 2', lines)
        self.assertIn('drm_call_seconds_total{system="conventional"} 2.5', lines)
        self.assertIn('drm_alerts_total{rule="fire"} 1', lines)
        self.assertIn('drm_uploads_total{result="failed",target="Rdio Scanner (1)"} 1', lines)
        self.assertIn("drm_upload_queue 2", lines)
        self.assertIn("drm_start_time_seconds 1700000000.0", lines)
        self.assertEqual(text.count("# TYPE drm_channel_up gauge"), 1)
        self.assertEqual(text.count("# TYPE drm_calls_total counter"), 1)
        names = [l.split("{")[0].split(" ")[0] for l in lines if not l.startswith("#")]
        self.assertEqual(len(set(names)), len([n for i, n in enumerate(names) if i == 0 or names[i - 1] != n]),
                         "samples of one metric must be together")
        for line in lines:                                         # every sample follows its HELP/TYPE header
            if not line.startswith("#"):
                name = line.split("{")[0].split(" ")[0]
                self.assertIn(f"# TYPE {name} ", text)


if __name__ == "__main__":
    unittest.main()
