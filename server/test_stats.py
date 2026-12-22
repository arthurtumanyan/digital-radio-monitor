"""Statistics summary. Run from server/:  python3 -m unittest test_stats"""
import os
import time
import unittest

import stats


def rec(freq, start, end, call=None, emergency=False):
    return {"frequency": freq, "start": start, "end": end, "call": call, "emergency": emergency}


class SummaryTests(unittest.TestCase):
    def test_summary(self):
        items = [
            rec("446.0000M", "2026-12-20T10:00:00", "2026-12-20T10:00:10",
                {"talkgroup": 9, "source": 77, "duration": 10, "talkgroup_alias": "Fire", "source_alias": "E5"}),
            rec("446.0000M", "2026-12-20T10:30:00", "2026-12-20T10:30:05",
                {"talkgroup": 9, "source": 78, "duration": 5, "encrypted": True}),
            rec("446.0000M", "2026-12-21T22:00:00", "2026-12-21T22:00:04",
                {"talkgroup": 100, "source": 77, "duration": 4, "emergency": True, "system": "T3"}),
            rec("446.3000M", "2026-12-21T22:10:00", "2026-12-21T22:25:00", None, emergency=True),
            rec("446.3000M", "bad", "bad"),
        ]
        d = stats.summarize(items, 1)
        self.assertEqual(d["totals"], {"recordings": 5, "seconds": 919.0, "keyword_alerts": 1, "calls": 3,
                                       "encrypted": 1, "radio_emergencies": 1})
        self.assertEqual(d["talkgroups"][0], {"talkgroup": 9, "alias": "Fire", "calls": 2, "seconds": 15.0})
        self.assertEqual(d["sources"][0], {"source": 77, "alias": "E5", "calls": 2, "seconds": 14.0})
        chans = {c["channel"]: c for c in d["channels"]}
        self.assertEqual(set(chans), {"446.0000M", "446.3000M", "T3"})
        self.assertEqual((chans["446.3000M"]["seconds"], chans["446.3000M"]["occupancy"]), (900.0, 1.04))
        self.assertEqual((d["by_hour"][10], d["by_hour"][22], sum(d["by_hour"])), (2, 2, 4))
        self.assertEqual(d["by_day"], [{"day": "2026-12-20", "recordings": 2}, {"day": "2026-12-21", "recordings": 2}])

    def test_viewer_time_zone(self):
        # The server keeps recordings in its own time (UTC here); a viewer in Yerevan (UTC+4) sees their hours.
        saved = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"; time.tzset()
        self.addCleanup(lambda: (os.environ.__setitem__("TZ", saved) if saved else os.environ.pop("TZ", None), time.tzset()))
        items = [rec("446.0000M", "2026-12-21T22:00:00", "2026-12-21T22:00:04"),
                 rec("446.0000M", "2026-12-21T10:00:00", "2026-12-21T10:00:04")]
        d = stats.summarize(items, 1, 240)
        self.assertEqual((d["by_hour"][2], d["by_hour"][14], sum(d["by_hour"])), (1, 1, 2))
        self.assertEqual(d["by_day"], [{"day": "2026-12-21", "recordings": 1}, {"day": "2026-12-22", "recordings": 1}])
        self.assertEqual(stats.summarize(items, 1)["by_hour"][22], 1)        # no offset: the server's own hours

    def test_empty(self):
        d = stats.summarize([], 7)
        self.assertEqual((d["totals"], d["talkgroups"], d["by_hour"]), ({}, [], [0] * 24))


if __name__ == "__main__":
    unittest.main()
