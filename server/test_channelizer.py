"""Unit tests for the pure planning logic. Run: python3 -I -m unittest test_channelizer (from server/)."""
import os
import unittest
import threading
from unittest import mock
from channelizer import (ChannelFeed, SquelchGate, plan_channels, freq_to_hz, canonical_freq, chain_iq_commands,
                         chain_audio_commands, block_level_db, parse_squelch, PlanError, SAMPLE_RATE)

MODES = {"dmr": {}, "dpmr": {}}
FOUR = [{"frequency": "446.0000M"}, {"frequency": "446.0750M"}, {"frequency": "446.2250M"},
        {"frequency": "446.3000M", "decoder_mode": "dpmr", "trim_hz": 1500}]


class PlanTests(unittest.TestCase):
    def test_freq_parse(self):
        self.assertEqual(freq_to_hz("446.2250M"), 446225000)
        self.assertEqual(freq_to_hz("144.150k"), 144150)
        self.assertEqual(freq_to_hz("439925000"), 439925000)
        with self.assertRaises(PlanError):
            freq_to_hz("abc")

    def test_canonical_freq(self):
        for raw, want in (("446.3", "446.3000M"), ("446.3M", "446.3000M"), ("446.225m", "446.2250M"),
                          ("446", "446.0000M"), ("446.22525M", "446.22525M"), ("144.150k", "144.150k"), ("abc", "abc")):
            self.assertEqual(canonical_freq(raw), want)
        p = plan_channels([{"frequency": "446.0"}, {"frequency": "446.3"}], MODES)
        self.assertEqual([c["freq"] for c in p["channels"]], ["446.0000M", "446.3000M"])

    def test_four_channel_plan(self):
        p = plan_channels(FOUR, MODES)
        self.assertEqual(p["center_hz"], 446165000)                       # midpoint 446.15 would mirror 446.0<->446.3
        self.assertEqual([c["offset_hz"] for c in p["channels"]], [-165000, -90000, 60000, 136500])
        self.assertEqual([c["port"] for c in p["channels"]], [7355, 7356, 7357, 7358])
        self.assertEqual(p["channels"][3]["mode"], "dpmr")
        self.assertEqual(p["channels"][0]["mode"], "dmr")      # default

    def test_dc_spike_nudge(self):
        p = plan_channels([{"frequency": "446.0M"}, {"frequency": "446.1M"}, {"frequency": "446.2M"}], MODES)
        self.assertTrue(all(abs(c["offset_hz"]) >= 20000 for c in p["channels"]))

    def test_no_channel_on_another_channels_image(self):
        for chans in (["446.0M", "446.225M"], ["446.0M", "446.075M", "446.225M", "446.3M"], ["446.0M", "446.1M", "446.2M"]):
            p = plan_channels([{"frequency": f} for f in chans], MODES)
            hz = [c["hz"] for c in p["channels"]]
            for i, f in enumerate(hz):
                self.assertGreaterEqual(abs(f - p["center_hz"]), 20000)
                for j, g in enumerate(hz):
                    if i != j:
                        self.assertGreaterEqual(abs(2 * p["center_hz"] - f - g), 25000, (chans, f, g))

    def test_rejections(self):
        for bad in ([], None, [{"x": 1}], [{"frequency": "445.5M", "decoder_mode": "nope"}],
                    [{"frequency": "445.5M"}, {"frequency": "445.500M"}],
                    [{"frequency": "445.5M"}, {"frequency": "446.5M"}]):
            with self.assertRaises(PlanError):
                plan_channels(bad, MODES)

    def test_disabled_channels(self):
        four = [dict(c) for c in FOUR]
        four[1]["enabled"] = False
        four[3]["enabled"] = "false"
        p = plan_channels(four, MODES)
        self.assertEqual([c["freq"] for c in p["channels"]], ["446.0000M", "446.2250M"])
        self.assertEqual(p["center_hz"], 446127500)                       # span shrinks to the enabled ones
        self.assertEqual([c["port"] for c in p["channels"]], [7355, 7356])
        # a far-away DISABLED channel must not widen the span or be rejected
        far = [{"frequency": "446.0M"}, {"frequency": "430M", "enabled": False}]
        self.assertEqual(len(plan_channels(far, MODES)["channels"]), 1)
        # all disabled: valid, nothing to run
        off = plan_channels([{"frequency": "446.0M", "enabled": False}], MODES)
        self.assertEqual(off, {"center_hz": None, "channels": []})
        # but a disabled channel is still validated
        with self.assertRaises(PlanError):
            plan_channels([{"frequency": "446.0M"}, {"frequency": "446.1M", "decoder_mode": "zz", "enabled": False}], MODES)

    def test_chain(self):
        iq = chain_iq_commands(-150000)
        self.assertEqual(iq[1], ["csdr", "shift_addition_cc", repr(150000 / SAMPLE_RATE)])
        self.assertEqual(iq[-1], ["csdr", "bandpass_fir_fft_cc", "-0.125", "0.125", "0.05"])        # default 12 kHz
        self.assertEqual(chain_iq_commands(0, 24)[-1][2:4], ["-0.25", "0.25"])
        self.assertEqual(chain_iq_commands(0, 8)[-1][2:4], ["-0.08333333333333333", "0.08333333333333333"])
        self.assertEqual(chain_audio_commands(), [["csdr", "fmdemod_quadri_cf"], ["csdr", "convert_f_s16"]])

    def test_bandwidth_and_squelch_per_channel(self):
        p = plan_channels([{"frequency": "446.0M"},
                           {"frequency": "446.2M", "bandwidth_khz": 8, "squelch_db": "-35.55"},
                           {"frequency": "446.1M", "squelch_db": ""}], MODES)
        by = {c["freq"]: c for c in p["channels"]}
        self.assertEqual((by["446.0000M"]["bandwidth_khz"], by["446.0000M"]["squelch_db"]), (12, None))   # defaults
        self.assertEqual((by["446.2000M"]["bandwidth_khz"], by["446.2000M"]["squelch_db"]), (8, -35.5))
        self.assertIsNone(by["446.1000M"]["squelch_db"])
        for bad in ({"bandwidth_khz": 10}, {"bandwidth_khz": "x"}, {"squelch_db": 5}, {"squelch_db": 0},
                    {"squelch_db": -200}, {"squelch_db": "loud"}):
            with self.assertRaises(PlanError, msg=str(bad)):
                plan_channels([{"frequency": "446.0M", **bad}], MODES)
        self.assertEqual(parse_squelch(None), None)
        self.assertEqual(parse_squelch(-40), -40.0)


class PipeSizeTests(unittest.TestCase):
    def test_small_pipe_is_retried_while_dropping(self):
        import channelizer
        f = ChannelFeed.__new__(ChannelFeed)           # no socket or processes: only the drop/retry path
        f.ch, f.stdin_fd, f._sink_fd = {"freq": "446.0000M"}, -1, -1
        f.dropped, f.pipe_size, f._pipe_retry = 0, 4096, 0.0
        logs, sizes = [], iter([4096, 4096, channelizer.PIPE_SIZE, channelizer.PIPE_SIZE])
        f.log = logs.append
        with mock.patch.object(channelizer, "write_chunk", return_value=False), \
                mock.patch.object(channelizer, "grow_pipe", side_effect=lambda fd: next(sizes)) as grow, \
                mock.patch.object(channelizer.time, "monotonic", side_effect=[100.0, 101.0, 106.0]):
            f.feed(b"x")                                # first drop: retry, still small
            f.feed(b"x")                                # within PIPE_RETRY_S: no retry
            f.feed(b"x")                                # retry succeeds
        self.assertEqual(grow.call_count, 4)
        self.assertEqual((f.dropped, f.pipe_size), (3, channelizer.PIPE_SIZE))
        self.assertIn("enlarged", logs[-1])

    def test_grow_pipe_reports_actual_size(self):
        from channelizer import grow_pipe, PIPE_SIZE
        r, w = os.pipe()
        try:
            self.assertIn(grow_pipe(w), (PIPE_SIZE, 65536))   # 64 KB if this host is already over its pipe quota
        finally:
            os.close(r); os.close(w)


class SquelchTests(unittest.TestCase):
    def run_levels(self, gate, levels):
        """Returns, per input block (labelled by index), how many blocks came out and which."""
        out = []
        for i, lv in enumerate(levels):
            out.append([b for b in gate.process(lv, i)])
        return out

    def test_disabled_is_always_open(self):
        g = SquelchGate(None)
        self.assertEqual(self.run_levels(g, [-90, -10, -90]), [[0], [1], [2]])
        self.assertTrue(g.open)

    def test_closed_until_level_then_preroll_then_hang(self):
        g = SquelchGate(-40, hang=3, preroll=2)
        res = self.run_levels(g, [-60, -60, -60, -60, -30, -60, -60, -60, -60, -60])
        self.assertEqual(res[0:4], [[], [], [], []])                 # quiet: nothing forwarded
        self.assertEqual(res[4], [2, 3, 4])                          # opens: 2 pre-roll blocks + the loud one
        self.assertEqual(res[5:7], [[5], [6]])                       # hang time keeps it open
        self.assertEqual(res[7:], [[], [], []])                      # then closes
        self.assertFalse(g.open)

    def test_hang_is_rearmed_by_new_signal(self):
        g = SquelchGate(-40, hang=3, preroll=0)
        res = self.run_levels(g, [-30, -60, -60, -30, -60, -60, -60, -60])
        self.assertEqual([len(r) for r in res], [1, 1, 1, 1, 1, 1, 0, 0])

    def test_live_threshold_change(self):
        g = SquelchGate(-40, hang=1, preroll=0)
        self.assertEqual(g.process(-50, "a"), [])
        g.set_threshold(-60)
        self.assertEqual(g.process(-50, "b"), ["b"])
        g.set_threshold(None)
        self.assertEqual(g.process(-99, "c"), ["c"])

    def test_block_level(self):
        import array
        loud = array.array("f", [1.0, 0.0] * 4800).tobytes()
        quiet = array.array("f", [0.01, 0.0] * 4800).tobytes()
        self.assertAlmostEqual(block_level_db(loud), 0.0, places=3)
        self.assertAlmostEqual(block_level_db(quiet), -40.0, places=1)
        self.assertLess(block_level_db(bytes(38400)), -100)


class FeedRestartTests(unittest.TestCase):
    def test_port_free_immediately_after_stop(self):
        ch = {"freq": "x", "port": 7391, "offset_hz": 0}
        for _ in range(3):                      # restart back-to-back, as the supervisor does
            f = ChannelFeed(ch, lambda m: None)
            f._accept_thread = threading.Thread(target=f._accept_loop, daemon=True)
            f._accept_thread.start()
            f.stop()


if __name__ == "__main__":
    unittest.main()
