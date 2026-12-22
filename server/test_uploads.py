"""Call uploads (Rdio Scanner, OpenMHz, Broadcastify Calls) and the MQTT publisher, against local fake services.
Run from server/:  python3 -m unittest test_uploads"""
import email.parser
import email.policy
import http.server
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock

import mqtt
import uploads

CALL = {"talkgroup": 9, "source": 2501234, "frequency": "446.2250M", "start": 1797851175, "end": 1797851180,
        "duration": 4.6, "emergency": True, "talkgroup_alias": "Fire", "talkgroup_tag": "Fire Dispatch",
        "talkgroup_category": "Fire", "source_alias": "Engine 5"}


class Service:
    """Fake HTTP service recording each request's method, path, headers, form fields and files."""

    def __init__(self, answer=lambda h: (200, b"Call imported successfully.")):
        self.requests = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                fields, files = {}, {}
                if self.headers.get("Content-Type", "").startswith("multipart/form-data"):
                    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                        f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + body)
                    for part in msg.iter_parts():
                        name = part.get_param("name", header="content-disposition")
                        if part.get_filename():
                            files[name] = (part.get_filename(), part.get_content_type(), part.get_payload(decode=True))
                        else:
                            fields[name] = part.get_payload(decode=True).decode()
                outer.requests.append({"method": self.command, "path": self.path, "type": self.headers.get("Content-Type"),
                                       "fields": fields, "files": files, "body": body})
                status, text = answer(self)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(text)

            do_POST = do_PUT = handle_any

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def recording(tmp):
    wav = os.path.join(tmp, "voice-446.2250M-dmr-8K-1797851175-1797851180-9_2501234.wav")
    with wave.open(wav, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\x00\x01" * 8000)
    mp3 = wav[:-4] + ".mp3"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", wav, mp3], check=True)
    return mp3


class TargetTests(unittest.TestCase):
    def test_clean_and_mask(self):
        t = uploads.clean_target({"type": "rdioscanner", "url": "http://rdio.lan/", "system": "7", "api_key": "k",
                                  "allow": ["9*", ""], "deny": ["99"]})
        self.assertEqual((t["url"], t["system"], t["allow"], t["deny"], t["enabled"]), ("http://rdio.lan", "7", ["9*"], ["99"], True))
        self.assertEqual(uploads.clean_target({"type": "openmhz", "system": "yerevan", "api_key": "k"})["url"], "https://api.openmhz.com")
        shown = uploads.masked([t])[0]
        self.assertEqual(shown["api_key"], uploads.MASK)
        again = uploads.clean_target(shown, {t["id"]: t})
        self.assertEqual(again["api_key"], "k")
        for bad in ({"type": "x"}, {"type": "rdioscanner", "url": "ftp://x", "system": "1", "api_key": "k"},
                    {"type": "broadcastify", "system": "abc", "api_key": "k"}, {"type": "rdioscanner", "url": "http://x", "system": "1"},
                    {"type": "rdioscanner", "url": "http://x", "system": "1", "api_key": uploads.MASK}):
            with self.assertRaises(uploads.TargetError):
                uploads.clean_target(bad)

    def test_wants(self):
        t = uploads.clean_target({"type": "rdioscanner", "url": "http://x", "system": "1", "api_key": "k", "allow": ["9", "1*"], "deny": ["13"]})
        self.assertTrue(uploads.wants(t, {"talkgroup": 9}))
        self.assertTrue(uploads.wants(t, {"talkgroup": 12}))
        self.assertFalse(uploads.wants(t, {"talkgroup": 13}))
        self.assertFalse(uploads.wants(t, {"talkgroup": 5}))
        self.assertFalse(uploads.wants(t, None))
        self.assertFalse(uploads.wants(dict(t, enabled=False), {"talkgroup": 9}))

    def test_freq_hz(self):
        self.assertEqual([uploads.freq_hz(f) for f in ("446.2250M", "144.150k", "433920000", "", "x")],
                         [446225000, 144150, 433920000, 0, 0])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
class SendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = recording(self.tmp)

    def service(self, answer=None):
        s = Service(answer) if answer else Service()
        self.addCleanup(s.close)
        return s

    def test_rdioscanner(self):
        s = self.service()
        t = uploads.clean_target({"type": "rdioscanner", "url": s.url, "system": "3", "api_key": "secret"})
        self.assertEqual(uploads.send(t, CALL, self.path), (True, "Call imported successfully."))
        r = s.requests[0]
        self.assertEqual(r["path"], "/api/call-upload")
        f = r["fields"]
        self.assertEqual((f["key"], f["system"], f["talkgroup"], f["frequency"], f["source"], f["talkgroupLabel"], f["audioType"]),
                         ("secret", "3", "9", "446225000", "2501234", "Fire", "audio/mpeg"))
        self.assertEqual(f["dateTime"], "2026-12-21T11:06:15Z")
        self.assertEqual(json.loads(f["sources"]), [{"pos": 0, "src": 2501234, "tag": "Engine 5"}])
        name, mime, data = r["files"]["audio"]
        self.assertTrue(name.endswith("9_2501234.mp3") and data[:3] in (b"ID3", b"\xff\xfb"))

    def test_openmhz_gets_m4a(self):
        s = self.service()
        t = uploads.clean_target({"type": "openmhz", "url": s.url, "system": "yerevan", "api_key": "k"})
        ok, _ = uploads.send(t, CALL, self.path)
        self.assertTrue(ok)
        r = s.requests[0]
        self.assertEqual(r["path"], "/yerevan/upload")
        f = r["fields"]
        self.assertEqual((f["api_key"], f["talkgroup_num"], f["start_time"], f["stop_time"], f["emergency"], f["call_length"]),
                         ("k", "9", "1797851175", "1797851180", "1", "5"))
        name, mime, data = r["files"]["call"]
        self.assertEqual((name[-4:], mime), (".m4a", "audio/aac"))
        self.assertIn(b"ftyp", data[:16])

    def test_broadcastify_two_steps(self):
        put = self.service()
        meta = self.service(lambda h: (200, f"0 {put.url.replace('http://', 'https://')}/put/abc".encode()))
        t = uploads.clean_target({"type": "broadcastify", "url": meta.url + "/call-upload", "system": "1234", "api_key": "k"})
        # Broadcastify answers with an https upload URL; the fake listens on http, so the scheme is swapped here.
        orig = uploads._http
        uploads._http = lambda url, data=None, headers=None, method="POST": orig(url.replace("https://", "http://"), data, headers, method)
        try:
            ok, msg = uploads.send(t, CALL, self.path)
        finally:
            uploads._http = orig
        self.assertTrue(ok, msg)
        f = meta.requests[0]["fields"]
        self.assertEqual((f["apiKey"], f["systemId"], f["tg"], f["src"], f["ts"], f["freq"], f["enc"], f["srcId_alias"], f["callDuration"]),
                         ("k", "1234", "9", "2501234", "1797851175", "446.225", "m4a", "Engine 5", "4.6"))
        self.assertEqual((put.requests[0]["method"], put.requests[0]["path"], put.requests[0]["type"]), ("PUT", "/put/abc", "audio/aac"))
        self.assertIn(b"ftyp", put.requests[0]["body"][:16])

    def test_broadcastify_rejection_and_errors(self):
        meta = self.service(lambda h: (200, b"1 call too short"))
        t = uploads.clean_target({"type": "broadcastify", "url": meta.url, "system": "1", "api_key": "k"})
        self.assertEqual(uploads.send(t, CALL, self.path), (False, "1 call too short"))
        bad = self.service(lambda h: (401, b"bad key"))
        t = uploads.clean_target({"type": "rdioscanner", "url": bad.url, "system": "1", "api_key": "k"})
        self.assertEqual(uploads.send(t, CALL, self.path), (False, "HTTP 401: bad key"))
        t = uploads.clean_target({"type": "rdioscanner", "url": "http://127.0.0.1:9", "system": "1", "api_key": "k"})
        ok, msg = uploads.send(t, CALL, self.path)
        self.assertFalse(ok)
        self.assertTrue(msg.startswith("could not connect"))

    def test_uploader_retries_and_records(self):
        answers = iter([(500, b"busy"), (200, b"ok")])
        s = self.service(lambda h: next(answers))
        t = uploads.clean_target({"type": "rdioscanner", "url": s.url, "system": "1", "api_key": "k", "allow": ["9"]})
        logs = []
        with mock.patch.object(uploads, "RETRY_WAIT_S", 0.1):
            u = uploads.Uploader(lambda: [t], logs.append)
            self.assertEqual(u.submit(self.path, dict(CALL, talkgroup=10)), 0)      # not in the allow list
            self.assertEqual(u.submit(self.path, CALL), 1)
            for _ in range(100):
                if u.recent()[0]:
                    break
                time.sleep(0.05)
        recent, queued = u.recent()
        self.assertEqual(([r["ok"] for r in recent], queued), ([True], 0))
        self.assertEqual(u.counts(), ({("Rdio Scanner (1)", True): 1}, 0))   # retries count once, by their end
        self.assertEqual(len(s.requests), 2)
        self.assertTrue(any("try 2 of 3" in l for l in logs) and any(l.startswith("Uploaded") for l in logs))


class Broker:
    """Accepts MQTT connections, answers CONNACK (or `refuse`), records CONNECT and PUBLISH packets."""

    def __init__(self, refuse=0):
        self.packets = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.refuse = refuse
        threading.Thread(target=self._serve, daemon=True).start()

    def _read(self, c):
        head = c.recv(1)
        if not head:
            return None
        n, mult = 0, 1
        while True:
            b = c.recv(1)[0]
            n += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        body = b""
        while len(body) < n:
            body += c.recv(n - len(body))
        return head[0], body

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                while True:
                    p = self._read(c)
                    if p is None:
                        break
                    self.packets.append(p)
                    if p[0] == mqtt.CONNECT:
                        c.sendall(bytes([mqtt.CONNACK, 2, 0, self.refuse]))
                    if p[0] == mqtt.DISCONNECT:
                        break

    def close(self):
        self.sock.close()


class MqttTests(unittest.TestCase):
    def test_publish(self):
        b = Broker()
        self.addCleanup(b.close)
        cfg = mqtt.clean_config({"enabled": True, "host": "127.0.0.1", "port": b.port, "topic": "/drm/", "username": "u", "password": "p"})
        mqtt.publish(cfg, "drm/call", {"talkgroup": 9, "text": "Օգնություն"}, retain=True)
        time.sleep(0.2)
        kinds = [k for k, _ in b.packets]
        self.assertEqual(kinds, [mqtt.CONNECT, mqtt.PUBLISH | 1, mqtt.DISCONNECT])
        connect = b.packets[0][1]
        self.assertEqual(connect[:6], b"\x00\x04MQTT")
        self.assertEqual(connect[7] & 0xC0, 0xC0)                       # username and password flags
        body = b.packets[1][1]
        tlen = struct.unpack("!H", body[:2])[0]
        self.assertEqual(body[2:2 + tlen], b"drm/call")
        self.assertEqual(json.loads(body[2 + tlen:]), {"talkgroup": 9, "text": "Օգնություն"})
        self.assertEqual(cfg["topic"], "drm")

    def test_long_payload_and_refusal(self):
        b = Broker()
        self.addCleanup(b.close)
        cfg = {"host": "127.0.0.1", "port": b.port}
        mqtt.publish(cfg, "t", b"x" * 300)                             # two-byte remaining length
        time.sleep(0.2)
        self.assertEqual(len(b.packets[1][1]), 2 + 1 + 300)
        r = Broker(refuse=5)
        self.addCleanup(r.close)
        with self.assertRaises(ValueError):
            mqtt.publish({"host": "127.0.0.1", "port": r.port}, "t", b"x")

    def test_config_and_publisher(self):
        with self.assertRaises(ValueError):
            mqtt.clean_config({"enabled": True, "host": ""})
        with self.assertRaises(ValueError):
            mqtt.clean_config({"host": "h", "port": 70000})
        kept = mqtt.clean_config({"host": "h", "password": "********"}, {"password": "old"})
        self.assertEqual(kept["password"], "old")
        logs = []
        p = mqtt.Publisher(lambda: {"enabled": False, "host": "h"}, logs.append)
        self.assertFalse(p.send("call", {}))
        p = mqtt.Publisher(lambda: {"enabled": True, "host": "127.0.0.1", "port": 9, "topic": "drm"}, logs.append)
        self.assertTrue(p.send("call", {}))
        p.send("call", {})
        time.sleep(0.5)
        self.assertEqual(len(logs), 1)                                   # one log line per run of failures


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
class ServerHookTests(unittest.TestCase):
    """In-process: a finished call goes to the uploader, MQTT and CALL_SCRIPT."""

    def test_finished_call_is_sent_everywhere(self):
        sys.modules.setdefault("pymongo", None)
        import server
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = recording(tmp)
        with open(path + ".call.json", "w") as f:
            json.dump(CALL, f)
        svc = Service()
        self.addCleanup(svc.close)
        broker = Broker()
        self.addCleanup(broker.close)
        script, out = os.path.join(tmp, "hook.sh"), os.path.join(tmp, "hook.out")
        with open(script, "w") as f:
            f.write(f'#!/bin/sh\necho "$1|$2" > {out}\n')
        os.chmod(script, 0o755)
        saved = {k: server._settings.get(k) for k in ("uploads", "mqtt", "alert_rules")}
        self.addCleanup(lambda: server._settings.update(saved))
        server._settings.update(alert_rules=[], uploads=[uploads.clean_target(
            {"type": "rdioscanner", "url": svc.url, "system": "1", "api_key": "k"})],
            mqtt=mqtt.clean_config({"enabled": True, "host": "127.0.0.1", "port": broker.port, "topic": "drm"}))
        calls_counted = lambda: server.counters.values.get(("drm_calls_total", (("system", "conventional"),)), 0)
        calls_before = calls_counted()
        with mock.patch.dict(os.environ, {"CALL_SCRIPT": script}):
            server._on_recording(path)
            for _ in range(100):
                if svc.requests and os.path.exists(out) and len(broker.packets) >= 3:
                    break
                time.sleep(0.05)
        self.assertEqual(svc.requests[0]["fields"]["talkgroup"], "9")
        with open(out) as f:
            self.assertEqual(f.read().strip(), f"{path}|{path}.call.json")
        body = broker.packets[1][1]
        self.assertEqual(body[2:2 + 8], b"drm/call")
        msg = json.loads(body[10:])
        self.assertEqual((msg["talkgroup"], msg["frequency"]), (9, "446.2250M"))
        self.assertEqual(calls_counted() - calls_before, 1)


if __name__ == "__main__":
    unittest.main()
