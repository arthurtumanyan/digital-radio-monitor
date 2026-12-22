"""HTTP regression tests: starts the real server (no Mongo, no decoder binaries needed) in a temp dir.
Run from server/:  python3 -m unittest test_api"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from test_webhook import Receiver

HERE = os.path.dirname(os.path.abspath(__file__))


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="dsdtest-")
        stub = os.path.join(cls.tmp, "stub"); os.makedirs(stub)
        with open(os.path.join(stub, "pymongo.py"), "w") as f:     # keep the test independent of Mongo/OpenSSL
            f.write('raise ImportError("stub")\n')
        voices = os.path.join(cls.tmp, "voices", "2026-10-20"); os.makedirs(voices)
        for name in ("446.0000M-dmr", "446.0000M-dmr", "446.2250M-dmr", "446.3000M-dpmr"):
            open(os.path.join(voices, f"voice-{name}-48K-{int(time.time()*1000) % 10**9}{len(os.listdir(voices))}-1792489999.mp3"), "w").close()
        cls.settings_path = os.path.join(cls.tmp, "settings.json")
        with open(cls.settings_path, "w") as f:
            json.dump({"page_size": 2, "frequency": "446.2250M", "gain": 0, "ppm": 0, "bandwidth": 12, "squelch": 0,
                       "device_index": 0, "decoder_mode": "dmr", "auto_transcribe": False,
                       "archive_dir": os.path.join(cls.tmp, "voices"), "channels": []}, f)
        cls.port = free_port()
        env = {**os.environ, "ROOT_DIR": cls.tmp, "PORT": str(cls.port), "PYTHONPATH": stub, "ALLOWED_HOSTS": "radio.test"}
        env.pop("MONGO_URL", None)
        cls.proc = subprocess.Popen([sys.executable, "-u", "server.py"], cwd=HERE, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(cls.url("/health"), timeout=1); break
            except Exception:
                time.sleep(0.25)
        else:
            raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate(); cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def url(cls, path):
        return f"http://127.0.0.1:{cls.port}{path}"

    def get(self, path):
        with urllib.request.urlopen(self.url(path), timeout=5) as r:
            return r.status, r.headers, r.read()

    def getj(self, path):
        return json.loads(self.get(path)[2])

    def post(self, body, path="/api/settings"):
        req = urllib.request.Request(self.url(path), data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def saved(self):
        with open(self.settings_path) as f:
            return json.load(f)

    # ── static / PWA ──────────────────────────────────────────────────────────
    def test_pages_and_pwa_assets(self):
        for path, ctype in (("/", "text/html"), ("/health", "text/plain"), ("/css/app.css", "text/css"),
                            ("/js/app.js", "application/javascript"), ("/manifest.webmanifest", "application/manifest+json"),
                            ("/icons/icon-192.png", "image/png"), ("/icons/icon-512.png", "image/png"),
                            ("/icons/icon-maskable-512.png", "image/png"), ("/sw.js", "application/javascript")):
            code, headers, body = self.get(path)
            self.assertEqual(code, 200, path)
            self.assertTrue(headers["Content-Type"].startswith(ctype), path)
            self.assertTrue(body, path)
        self.assertEqual(self.get("/sw.js")[1]["Service-Worker-Allowed"], "/")
        manifest = json.loads(self.get("/manifest.webmanifest")[2])
        self.assertEqual(manifest["display"], "standalone")
        self.assertTrue({"192x192", "512x512"} <= {i["sizes"] for i in manifest["icons"]})
        html = self.get("/")[2].decode()
        for needle in ('rel="manifest"', "viewport-fit=cover", 'id="channel-grid"', 'id="freq-chips"',
                       'id="log-source"', 'value="dmrplus"', 'id="rtl-mode-note"', 'id="add-channel-btn"', 'id="s-file-age"', 'id="s-min-kb"'):
            self.assertIn(needle, html)

    def test_no_path_traversal(self):
        for path in ("/css/../server.py", "/js/../server.py", "/../server.py", "/icons/../server.py",
                     "/html/../server.py", "/css/../../etc/passwd", "/icons/../../../../etc/hostname.png"):
            try:
                code, _, body = self.get(path)
            except urllib.error.HTTPError as e:
                code, body = e.code, b""
            self.assertFalse(code == 200 and (b"class Server" in body or b"root:" in body), f"{path} leaked a file")

    def test_audio_only_from_archive(self):
        archive_file = self.getj("/api/audio_files")["files"][0]["url"]
        code, headers, body = self.get(archive_file)
        self.assertEqual(code, 200)                                   # archive audio still plays (incl. empty test file)
        outside = os.path.join(self.tmp, "outside.mp3")
        open(outside, "wb").write(b"ID3")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get(outside)                                          # exists, but not under the archive dir
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError):
            self.get(archive_file.rsplit("/", 3)[0] + "/../outside.mp3")

    # ── settings ──────────────────────────────────────────────────────────────
    def test_settings_roundtrip_and_legacy_fields(self):
        code, r = self.post({"frequency": "446.0000M", "gain": 20.7, "ppm": 3, "bandwidth": 16, "squelch": 5,
                             "decoder_mode": "dmr", "file_size_limit_mb": 7, "file_max_age_minutes": 3, "bogus": 1})
        self.assertEqual(code, 200)
        s = self.saved()
        self.assertEqual((s["frequency"], s["gain"], s["ppm"], s["bandwidth"], s["squelch"]), ("446.0000M", 20.7, 3, 16, 5))
        self.assertEqual((s["file_size_limit_mb"], s["file_max_age_minutes"]), (7.0, 3.0))
        self.assertNotIn("bogus", s)
        self.post({"frequency": "446.2250M", "gain": 0, "ppm": 0, "bandwidth": 12, "squelch": 0, "file_max_age_minutes": 15})

    def test_channels_validation_normalization_and_enable_flag(self):
        for bad in ([{"frequency": "446.0M"}, {"frequency": "325M"}],                        # span too wide
                    [{"frequency": "446.0M", "decoder_mode": "zzz"}],                        # unknown mode
                    [{"frequency": "446.0M"}, {"frequency": "446.0000M"}],                   # duplicate
                    [{"frequency": "abc"}], [{"nofreq": 1}]):
            code, r = self.post({"channels": bad})
            self.assertEqual((code, r["ok"]), (400, False), bad)
        self.assertEqual(self.saved()["channels"], [])                                       # nothing applied on rejection
        self.assertEqual(self.post([1])[0], 400)                                             # non-object body

        code, r = self.post({"channels": [
            {"frequency": "446.0", "decoder_mode": "DMR", "junk": 1},
            {"frequency": "446.075M", "enabled": False},
            {"frequency": "446.2250M"},
            {"frequency": "446.3", "decoder_mode": "dpmr", "trim_hz": "1500", "enabled": "false"}]})
        self.assertEqual(code, 200)
        self.assertEqual(self.saved()["channels"], [
            {"frequency": "446.0000M", "decoder_mode": "dmr"},
            {"frequency": "446.0750M", "decoder_mode": "dmr", "enabled": False},
            {"frequency": "446.2250M", "decoder_mode": "dmr"},
            {"frequency": "446.3000M", "decoder_mode": "dpmr", "trim_hz": 1500, "enabled": False}])

        # a far-away DISABLED channel is allowed (it never enters the capture span)
        self.assertEqual(self.post({"channels": [{"frequency": "446.0M"}, {"frequency": "430M", "enabled": False}]})[0], 200)
        # all disabled is valid
        self.assertEqual(self.post({"channels": [{"frequency": "446.0M", "enabled": False}]})[0], 200)
        # empty list = single-frequency mode
        self.assertEqual(self.post({"channels": []})[0], 200)
        self.assertEqual(self.saved()["channels"], [])

    def test_per_channel_bandwidth_squelch_and_min_recording(self):
        for bad in ({"bandwidth_khz": 10}, {"squelch_db": 3}, {"squelch_db": "loud"}, {"squelch_db": -999}):
            code, r = self.post({"channels": [{"frequency": "446.0M", **bad}]})
            self.assertEqual((code, r["ok"]), (400, False), bad)
        code, _ = self.post({"channels": [
            {"frequency": "446.0", "bandwidth_khz": 12, "squelch_db": ""},                   # defaults are not stored
            {"frequency": "446.1", "bandwidth_khz": "8", "squelch_db": "-36.25"}]})
        self.assertEqual(code, 200)
        self.assertEqual(self.saved()["channels"], [
            {"frequency": "446.0000M", "decoder_mode": "dmr"},
            {"frequency": "446.1000M", "decoder_mode": "dmr", "bandwidth_khz": 8, "squelch_db": -36.2}])
        self.assertEqual(self.post({"min_recording_kb": 150})[0], 200)
        self.assertEqual(self.saved()["min_recording_kb"], 150.0)
        self.assertEqual(self.post({"min_recording_kb": 0, "channels": []})[0], 200)
        self.assertEqual(self.saved()["min_recording_kb"], 0.0)

    def test_status_reflects_config(self):
        self.post({"channels": [{"frequency": "446.0M"}, {"frequency": "446.075M", "enabled": False}]})
        st = self.getj("/api/status")
        by = {c["frequency"]: c for c in st["channels"]}
        self.assertEqual(by["446.0750M"]["state"], "disabled")
        self.assertFalse(by["446.0750M"]["enabled"])
        self.assertTrue(by["446.0000M"]["enabled"])
        self.post({"channels": []})
        st = self.getj("/api/status")
        self.assertEqual((st["mode"], st["channels"]), ("single", []))

    # ── recordings ────────────────────────────────────────────────────────────
    def test_recordings_list_filter_pagination(self):
        d = self.getj("/api/audio_files")
        self.assertEqual((d["total"], d["page_size"], len(d["files"])), (4, 2, 2))
        self.assertEqual(self.getj("/api/audio_files?page=2")["page"], 2)
        d = self.getj("/api/audio_files?frequency=446.3000M")
        self.assertEqual(d["total"], 1)
        self.assertEqual((d["files"][0]["frequency"], d["files"][0]["modulation"]), ("446.3000M", "dpmr"))
        self.assertEqual(self.getj("/api/audio_files?frequency=446.0000M")["total"], 2)
        self.assertEqual(self.getj("/api/audio_files?frequency=nope")["total"], 0)
        self.assertEqual(self.getj("/api/audio_files?frequency=446.3000M&search=dpmr")["total"], 1)
        self.assertEqual(self.getj("/api/audio_files?frequency=446.3000M&search=dmr-")["total"], 0)
        self.assertEqual(self.getj("/api/audio_files?search=dpmr")["total"], 1)
        self.assertEqual(self.getj("/api/frequencies")["frequencies"], ["446.0000M", "446.2250M", "446.3000M"])

    def test_call_metadata_and_filters(self):
        day = os.path.join(self.tmp, "voices", "2026-12-21"); os.makedirs(day)
        self.addCleanup(shutil.rmtree, day, True)
        calls = {"voice-446.0000M-dmr-8K-1797851175-1797851177-9_2501234.mp3":
                 {"talkgroup": 9, "source": 2501234, "encrypted": True, "emergency": False, "slot": 2},
                 "voice-446.0000M-dmr-8K-1797851180-1797851190-100_77.mp3":
                 {"talkgroup": 100, "source": 77, "encrypted": False, "emergency": True, "slot": 1}}
        for name, meta in calls.items():
            open(os.path.join(day, name), "w").close()
            with open(os.path.join(day, name + ".call.json"), "w") as f:
                json.dump(meta, f)
        self.assertEqual(self.getj("/api/audio_files")["total"], 6)
        d = self.getj("/api/audio_files?talkgroup=9")
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["files"][0]["call"]["source"], 2501234)
        self.assertEqual(self.getj("/api/audio_files?source=77")["files"][0]["call"]["talkgroup"], 100)
        self.assertEqual(self.getj("/api/audio_files?encrypted=1")["files"][0]["call"]["talkgroup"], 9)
        self.assertEqual(self.getj("/api/audio_files?call_emergency=1")["files"][0]["call"]["talkgroup"], 100)
        self.assertEqual(self.getj("/api/audio_files?talkgroup=9&encrypted=1")["total"], 1)
        self.assertEqual(self.getj("/api/audio_files?talkgroup=9&call_emergency=1")["total"], 0)
        self.assertEqual(self.getj("/api/audio_files?talkgroup=9&search=2501234")["total"], 1)
        self.assertEqual(self.getj("/api/audio_files?frequency=446.2250M&talkgroup=9")["total"], 0)
        slices = [f for f in self.getj("/api/audio_files?frequency=446.3000M")["files"]]
        self.assertIsNone(slices[0]["call"])

    def test_recording_mode_settings(self):
        self.post({"recording_mode": "calls", "min_call_seconds": "2.5", "max_call_seconds": 300,
                   "keep_encrypted_calls": False})
        s = self.saved()
        self.assertEqual((s["recording_mode"], s["min_call_seconds"], s["max_call_seconds"], s["keep_encrypted_calls"]),
                         ("calls", 2.5, 300.0, False))
        self.post({"recording_mode": "bogus"})
        self.assertEqual(self.saved()["recording_mode"], "calls")
        self.post({"recording_mode": "slices", "min_call_seconds": 1, "max_call_seconds": 0, "keep_encrypted_calls": True})

    def test_talkgroup_lists(self):
        self.addCleanup(lambda: os.path.exists(os.path.join(self.tmp, "talkgroups.json"))
                        and os.remove(os.path.join(self.tmp, "talkgroups.json")))
        code, r = self.post({"kind": "talkgroups", "csv": "DEC,Mode,Name of Group,Tag\n9,A,Fire,F\n100,B,Noise,N\n",
                             "replace": True}, "/api/talkgroups/import")
        self.assertEqual((code, r["imported"], r["total"]), (200, 2, 2))
        code, r = self.post({"kind": "radio_ids", "csv": "2501234,Engine 5\n"}, "/api/talkgroups/import")
        self.assertEqual(r["total"], 1)
        d = self.getj("/api/talkgroups?kind=talkgroups")
        self.assertEqual(([i["id"] for i in d["items"]], d["total"], d["record_unknown"]), ([9, 100], 2, True))
        self.assertEqual(self.getj("/api/talkgroups?kind=talkgroups&q=noise")["items"][0]["record"], False)
        code, r = self.post({"kind": "talkgroups", "upsert": [{"id": 9, "name": "Fire Dispatch", "tag": "F"}],
                             "delete": [100]}, "/api/talkgroups")
        self.assertEqual((code, r["total"]), (200, 1))
        code, headers, body = self.get("/api/talkgroups/export?kind=talkgroups")
        self.assertEqual((code, headers["Content-Type"]), (200, "text/csv; charset=utf-8"))
        self.assertIn(b"9,A,Fire Dispatch,Fire Dispatch,9,,F,", body)
        self.assertEqual(self.raw("GET", "/api/talkgroups?kind=bogus", body=None), 400)
        self.assertEqual(self.post({"kind": "talkgroups", "csv": "Name\nx\n"}, "/api/talkgroups/import")[0], 400)
        self.assertEqual(self.post({"kind": "talkgroups", "upsert": "x"}, "/api/talkgroups")[0], 400)
        day = os.path.join(self.tmp, "voices", "2026-12-22"); os.makedirs(day)
        self.addCleanup(shutil.rmtree, day, True)
        name = "voice-446.0000M-dmr-8K-1797851175-1797851177-9_2501234.mp3"
        open(os.path.join(day, name), "w").close()
        with open(os.path.join(day, name + ".call.json"), "w") as f:
            json.dump({"talkgroup": 9, "source": 2501234}, f)
        call = self.getj("/api/audio_files?talkgroup=9")["files"][0]["call"]
        self.assertEqual((call["talkgroup_alias"], call["talkgroup_tag"], call["source_alias"]), ("Fire Dispatch", "F", "Engine 5"))

    def test_upload_and_mqtt_settings_hide_secrets(self):
        self.addCleanup(self.post, {"uploads": [], "mqtt": {"enabled": False, "host": ""}})
        code, r = self.post({"uploads": [{"type": "rdioscanner", "url": "http://rdio.lan", "system": "1", "api_key": "s3cret"}],
                             "mqtt": {"enabled": True, "host": "broker.lan", "password": "pw"}})
        self.assertEqual(code, 200)
        shown = self.getj("/api/settings")
        self.assertEqual((shown["uploads"][0]["api_key"], shown["mqtt"]["password"]), ("********", "********"))
        self.assertEqual(r["settings"]["uploads"][0]["api_key"], "********")
        self.assertEqual((self.saved()["uploads"][0]["api_key"], self.saved()["mqtt"]["password"]), ("s3cret", "pw"))
        code, _ = self.post({"uploads": shown["uploads"], "mqtt": shown["mqtt"]})      # saving the page back keeps them
        self.assertEqual((code, self.saved()["uploads"][0]["api_key"], self.saved()["mqtt"]["password"]), (200, "s3cret", "pw"))
        code, r = self.post({"uploads": [{"type": "openmhz", "system": "x"}]})
        self.assertEqual(code, 400)
        self.assertIn("API key", r["error"])
        self.assertEqual(self.post({"mqtt": {"enabled": True, "host": ""}})[0], 400)
        self.assertEqual(self.getj("/api/uploads"), {"recent": [], "queued": 0})

    def test_trunked_systems_settings(self):
        self.addCleanup(self.post, {"trunked_systems": [], "conventional_enabled": True})
        t3 = {"name": "T3", "protocol": "dmr", "device": "1", "frequency": "456.31875M"}
        code, r = self.post({"trunked_systems": [t3]})
        self.assertEqual(code, 200)
        self.assertEqual(self.saved()["trunked_systems"][0]["frequency"], "456.31875M")
        code, r = self.post({"trunked_systems": [dict(t3, device="0")]})              # the conventional dongle
        self.assertEqual(code, 400)
        self.assertIn("conventional channels", r["error"])
        self.assertEqual(self.post({"device_index": 1})[0], 400)                       # moving conventional onto it
        self.addCleanup(self.post, {"device_index": 0})
        self.assertEqual(self.post({"device_index": "a b"})[0], 400)                   # neither index nor serial
        self.assertEqual(self.post({"device_index": "KRB3LPDA"})[0], 200)              # a dongle's text serial
        self.assertEqual(self.saved()["device_index"], "KRB3LPDA")
        self.assertEqual(self.post({"device_index": 0})[0], 200)
        code, _ = self.post({"conventional_enabled": False, "trunked_systems": [dict(t3, device="0")]})
        self.assertEqual(code, 200)
        self.assertEqual(self.post({"conventional_enabled": True})[0], 400)            # would collide again
        st = self.getj("/api/status")
        self.assertEqual((st["conventional"], type(st["trunked"])), (False, list))

    def test_stats(self):
        d = self.getj("/api/stats?days=1")
        self.assertEqual((d["days"], d["totals"]["recordings"]), (1, 4))
        self.assertEqual(sum(c["recordings"] for c in d["channels"]), 4)
        self.assertEqual(self.getj("/api/stats?days=999")["days"], 90)
        self.assertEqual(self.raw("GET", "/api/stats?days=x", body=None), 400)
        self.assertEqual(self.getj("/api/stats?days=1&tz=240")["totals"]["recordings"], 4)
        self.assertEqual(self.raw("GET", "/api/stats?days=1&tz=x", body=None), 400)

    def test_metrics(self):
        status, headers, body = self.get("/metrics")
        text = body.decode()
        self.assertTrue(headers["Content-Type"].startswith("text/plain; version=0.0.4"))
        self.assertIn("# TYPE drm_start_time_seconds gauge", text)
        self.assertIn("drm_upload_queue 0", text)
        self.assertRegex(text, r'drm_capture_mode\{mode="[a-z]+"\} 1')

    def test_logs_api(self):
        self.assertIn("system", self.getj("/api/log_sources")["sources"])
        self.assertIsInstance(self.getj("/api/logs"), list)
        self.assertIsInstance(self.getj("/api/logs?channel=system&limit=5"), list)
        self.assertEqual(self.getj("/api/logs?channel=nope"), [])
        self.assertIsInstance(self.getj("/api/logs?limit=abc"), list)

    def test_test_alert_is_posted_as_json(self):
        rx = Receiver(204)
        try:
            code, r = self.post({"url": rx.url}, "/api/alerts/test")
            self.assertEqual((code, r["ok"], r["status"], r["error"]), (200, True, 204, None))
            ctype, body = rx.posts[0]
            self.assertEqual(ctype, "application/json")
            self.assertEqual((body["event"], body["text"], body["keywords"]), ("test", "Test alert from Digital Radio Monitor", []))
            self.assertIn("timestamp", body)
        finally:
            rx.close()

    def test_failures_are_reported(self):
        rx = Receiver(500)
        try:
            r = self.post({"url": rx.url}, "/api/alerts/test")[1]
            self.assertEqual((r["ok"], r["status"]), (False, 500))
            self.assertIn("HTTP 500", r["error"])
        finally:
            rx.close()
        self.assertIn("http://", self.post({"url": "ftp://example.invalid/x"}, "/api/alerts/test")[1]["error"])
        r = self.post({"url": "http://127.0.0.1:9/nothing"}, "/api/alerts/test")[1]                   # refused
        self.assertEqual((r["ok"], r["error"]), (False, "could not connect to the receiver"))        # no probing detail
        self.assertEqual(self.post({}, "/api/alerts/test")[1]["error"], "no webhook URL is set")       # none saved


    def test_redirects_are_not_followed(self):
        rx = Receiver(302)
        try:
            r = self.post({"url": rx.url}, "/api/alerts/test")[1]
            self.assertEqual((r["ok"], r["status"], len(rx.posts)), (False, 302, 1))
        finally:
            rx.close()

    def raw(self, method, path, body=b"{}", headers=None):
        req = urllib.request.Request(self.url(path), data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_cross_site_requests_are_refused(self):
        rx = Receiver(200)
        try:
            body = json.dumps({"url": rx.url}).encode()
            evil = {"Content-Type": "application/json", "Origin": "http://evil.example"}
            self.assertEqual(self.raw("POST", "/api/alerts/test", body, evil), 403)
            self.assertEqual(self.raw("POST", "/api/alerts/test", body, {"Content-Type": "text/plain"}), 415)   # no preflight
            self.assertEqual(self.raw("POST", "/api/settings", b'{"page_size": 50}', {"Content-Type": "text/plain"}), 415)
            self.assertEqual(self.raw("DELETE", "/api/live/taps?id=1", None, {"Origin": "http://evil.example"}), 403)
            self.assertEqual(rx.posts, [])
            same = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"}
            self.assertEqual(self.raw("POST", "/api/alerts/test", body, same), 200)                    # the page itself
            self.assertEqual(len(rx.posts), 1)
        finally:
            rx.close()


    def test_unknown_host_names_are_refused(self):
        """DNS rebinding: a foreign name pointed at this server is refused on every method, before routing."""
        for host in ("evil.example", "evil.example:80", "localhost.evil.example"):
            self.assertEqual(self.raw("GET", "/api/settings", None, {"Host": host}), 421, host)
            self.assertEqual(self.raw("POST", "/api/settings", b'{"page_size": 50}',
                                      {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/json"}), 421)
        for host in ("127.0.0.1", f"127.0.0.1:{self.port}", "192.0.2.10", "[::1]:80", "localhost", "RADIO.test", "radio.test:8080"):
            self.assertEqual(self.raw("GET", "/health", None, {"Host": host}), 200, host)
        self.assertNotEqual(self.saved()["page_size"], 50)

    def test_refused_host_log_is_bounded(self):
        for i in range(80):
            self.assertEqual(self.raw("GET", "/health", None, {"Host": f"flood{i}.example"}), 421)
        self.assertEqual(self.raw("GET", "/health", None, {"Host": "127.0.0.1"}), 200)   # still serving


if __name__ == "__main__":
    unittest.main()
