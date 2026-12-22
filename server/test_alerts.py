"""Alert rules: matching calls and transcripts, and the server firing them.
Run from server/:  python3 -m unittest test_alerts"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import alerts
from test_webhook import Receiver

CALL = {"talkgroup": 9, "source": 2501234, "emergency": True, "encrypted": False, "duration": 4.5,
        "talkgroup_alias": "Fire", "talkgroup_tag": "Fire Dispatch", "talkgroup_category": "Fire", "source_alias": "Engine 5"}


class RuleTests(unittest.TestCase):
    def rule(self, **kw):
        return alerts.clean_rule(kw)

    def test_clean(self):
        r = self.rule(talkgroups=["9", " 10 ", ""], sources=["ABC"], keywords=[" fire ", ""], tone="bogus", webhook=False)
        self.assertEqual((r["talkgroups"], r["sources"], r["keywords"], r["tone"], r["webhook"], r["enabled"]),
                         ([9, 10], ["ABC"], ["fire"], "beep", False, True))
        self.assertEqual(r["name"], "TG 9, 10; radio ABC; words: fire")
        with self.assertRaises(alerts.RuleError):
            alerts.clean_rule({"name": "everything"})
        with self.assertRaises(alerts.RuleError):
            alerts.clean_rule("x")

    def test_call_conditions(self):
        rules = [self.rule(name="tg", talkgroups=[9]), self.rule(name="other tg", talkgroups=[10]),
                 self.rule(name="radio", sources=[2501234]), self.rule(name="tag", tags=["fire dispatch"]),
                 self.rule(name="category", tags=["FIRE"]), self.rule(name="emerg", emergency=True),
                 self.rule(name="enc", encrypted=True), self.rule(name="off", talkgroups=[9], enabled=False),
                 self.rule(name="words", talkgroups=[9], keywords=["help"])]
        self.assertEqual([r["name"] for r in alerts.rules_for_call(rules, CALL)], ["tg", "radio", "tag", "category", "emerg"])
        self.assertEqual(alerts.rules_for_call(rules, None), [])          # time slices have no call metadata

    def test_transcript_words(self):
        rules = [self.rule(name="tg words", talkgroups=[9], keywords=["Help", "fire"]),
                 self.rule(name="any words", keywords=["mayday"]), self.rule(name="tg 10 words", talkgroups=[10], keywords=["help"])]
        got = [(r["name"], w) for r, w in alerts.rules_for_transcript(rules, CALL, "we need help, fire on floor 2")]
        self.assertEqual(got, [("tg words", ["Help", "fire"])])
        got = [(r["name"], w) for r, w in alerts.rules_for_transcript(rules, None, "MAYDAY mayday")]
        self.assertEqual(got, [("any words", ["mayday"])])


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("pymongo", None)
        import server
        cls.server = server

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.rx = Receiver()
        self.addCleanup(self.rx.close)
        s = self.server
        saved = {k: s._settings.get(k) for k in ("alert_rules", "alert_webhook_url", "emergency_keywords")}
        self.addCleanup(lambda: s._settings.update(saved))
        s._settings.update(alert_webhook_url=self.rx.url, emergency_keywords=[], alert_rules=[
            {"name": "Fire TG", "talkgroups": [9], "tone": "siren"},
            {"name": "Quiet", "sources": [2501234], "webhook": False},
            {"name": "Words on 9", "talkgroups": [9], "keywords": ["help"]},
        ])
        with s._alerts_lock:
            s._alerts.clear()
        self.path = os.path.join(self.tmp, "voice-446.0000M-dmr-8K-1797851175-1797851180-9_2501234.mp3")
        open(self.path, "wb").close()
        with open(self.path + ".call.json", "w") as f:
            json.dump({"talkgroup": 9, "source": 2501234, "emergency": False, "encrypted": False, "duration": 5}, f)

    def posts(self, n):
        for _ in range(50):
            if len(self.rx.posts) >= n:
                break
            time.sleep(0.1)
        return [p[1] for p in self.rx.posts]

    def test_call_rules_fire_when_a_call_is_archived(self):
        self.server._on_recording(self.path)
        with self.server._alerts_lock:
            got = list(self.server._alerts)
        self.assertEqual(sorted(a["rule"] for a in got), ["Fire TG", "Quiet"])
        fire = next(a for a in got if a["rule"] == "Fire TG")
        self.assertEqual((fire["tone"], fire["call"]["talkgroup"], fire["keywords"]), ("siren", 9, []))
        self.assertIn("TG 9 from 2501234", fire["text"])
        self.posts(1)
        time.sleep(0.3)                                                # a second post would arrive by now
        self.assertEqual([(p["event"], p["rule"]) for p in self.posts(1)], [("rule", "Fire TG")])   # "Quiet": no webhook

    def test_word_rules_fire_on_the_transcript(self):
        engine = SimpleNamespace(transcribe=lambda p: SimpleNamespace(text="Need HELP here", language="en", duration=5,
                                                                       engine="stub", segments=[]))
        with mock.patch.object(self.server, "get_stt_engine", return_value=engine):
            self.server.transcribe_file(self.path)
        with self.server._alerts_lock:
            got = list(self.server._alerts)
        self.assertEqual([(a["rule"], a["keywords"]) for a in got], [("Words on 9", ["help"])])
        self.assertEqual(self.posts(1)[0]["event"], "rule")

    def test_settings_validation(self):
        self.server.update_settings({"alert_rules": [{"name": "x", "talkgroups": ["5"]}]})
        self.assertEqual(self.server.get_setting("alert_rules")[0]["talkgroups"], [5])
        self.server.update_settings({"alert_rules": [{"name": "nothing"}]})
        self.assertEqual(self.server.get_setting("alert_rules")[0]["name"], "x")    # invalid list left the old one


if __name__ == "__main__":
    unittest.main()
