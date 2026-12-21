"""Optional login: sessions, tokens, lockout, and the server refusing what needs a session.
Run from server/:  python3 -m unittest test_access"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import access

HERE = os.path.dirname(os.path.abspath(__file__))


class AccessTests(unittest.TestCase):
    def test_off_without_password(self):
        a = access.Access(password="", tokens="")
        self.assertFalse(a.enabled)
        self.assertTrue(a.allowed(None, None))

    def test_sessions_tokens_and_lockout(self):
        a = access.Access(password="pw", tokens="tok1, tok2")
        self.assertFalse(a.allowed(None, None))
        self.assertTrue(a.allowed(None, "Bearer tok2"))
        self.assertFalse(a.allowed(None, "Bearer nope"))
        token, wait = a.login("pw", "1.2.3.4")
        self.assertTrue(token and not wait)
        cookie = f"other=1; {access.COOKIE}={token}"
        self.assertTrue(a.allowed(cookie, None))
        a.logout(cookie)
        self.assertFalse(a.allowed(cookie, None))
        for _ in range(access.MAX_FAILURES):
            self.assertEqual(a.login("bad", "5.6.7.8"), (None, 0))
        token, wait = a.login("pw", "5.6.7.8")
        self.assertIsNone(token)
        self.assertGreater(wait, 0)                                  # even the right password waits out the lockout
        self.assertTrue(a.login("pw", "1.2.3.4")[0])                 # other clients are not locked out

    def test_tokens_only(self):
        a = access.Access(password="", tokens="t")
        self.assertTrue(a.enabled)
        self.assertEqual(a.login("", "c"), (None, 0))                 # no password: browser sign-in is impossible
        self.assertTrue(a.allowed(None, "Bearer t"))

    def test_session_expiry(self):
        a = access.Access(password="pw", tokens="")
        token, _ = a.login("pw", "c")
        with mock.patch.object(access.time, "time", return_value=time.time() + (access.SESSION_DAYS + 1) * 86400):
            self.assertFalse(a.allowed(f"{access.COOKIE}={token}", None))

    def test_needs_login(self):
        for p in ("/api/settings", "/api/events", "/metrics", "/mnt/voices/2026-12-21/x.mp3", "/x.WAV"):
            self.assertTrue(access.needs_login(p), p)
        for p in ("/", "/index.html", "/js/app.js", "/css/app.css", "/icons/icon-192.png", "/health", "/api/login", "/api/auth"):
            self.assertFalse(access.needs_login(p), p)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="dsdauth-")
        stub = os.path.join(cls.tmp, "stub"); os.makedirs(stub)
        with open(os.path.join(stub, "pymongo.py"), "w") as f:
            f.write('raise ImportError("stub")\n')
        voices = os.path.join(cls.tmp, "voices", "2026-12-21"); os.makedirs(voices)
        cls.mp3 = os.path.join(voices, "voice-446.0000M-dmr-8K-1-2-9_77.mp3")
        with open(cls.mp3, "wb") as f:
            f.write(b"ID3")
        with open(os.path.join(cls.tmp, "settings.json"), "w") as f:
            json.dump({"archive_dir": os.path.join(cls.tmp, "voices"), "channels": [], "auto_transcribe": False}, f)
        import socket
        s = socket.socket(); s.bind(("127.0.0.1", 0)); cls.port = s.getsockname()[1]; s.close()
        env = {**os.environ, "ROOT_DIR": cls.tmp, "PORT": str(cls.port), "PYTHONPATH": stub,
               "ACCESS_PASSWORD": "open sesame", "API_TOKENS": "metrics-token"}
        env.pop("MONGO_URL", None)
        cls.proc = subprocess.Popen([sys.executable, "-u", "server.py"], cwd=HERE, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/health", timeout=1); break
            except Exception:
                time.sleep(0.25)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate(); cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, path, method="GET", body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"} if body is not None else {}
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers={**h, **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_flow(self):
        self.assertEqual(self.req("/")[0], 200)
        self.assertEqual(self.req("/js/app.js")[0], 200)
        self.assertEqual(json.loads(self.req("/api/auth")[2]), {"required": True, "authenticated": False})
        url = "/" + os.path.relpath(self.mp3, "/")
        for path in ("/api/settings", "/api/audio_files", url, "/api/events"):
            self.assertEqual(self.req(path)[0], 401, path)
        self.assertEqual(self.req("/api/settings", "POST", {"page_size": 5})[0], 401)
        self.assertEqual(self.req("/api/live/taps?id=1", "DELETE")[0], 401)
        self.assertEqual(self.req("/api/login", "POST", {"password": "nope"})[0], 401)
        code, headers, _ = self.req("/api/login", "POST", {"password": "open sesame"})
        self.assertEqual(code, 200)
        set_cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", set_cookie)
        cookie = {"Cookie": set_cookie.split(";")[0]}
        self.assertEqual(self.req("/api/settings", headers=cookie)[0], 200)
        self.assertEqual(self.req(url, headers=cookie)[0], 200)
        self.assertEqual(json.loads(self.req("/api/auth", headers=cookie)[2])["authenticated"], True)
        self.assertEqual(self.req("/api/stats", headers={"Authorization": "Bearer metrics-token"})[0], 200)
        self.assertEqual(self.req("/api/logout", "POST", {}, headers=cookie)[0], 200)
        self.assertEqual(self.req("/api/stats", headers={"Authorization": "Bearer other"})[0], 401)
        self.assertEqual(self.req("/api/settings", headers=cookie)[0], 401)


if __name__ == "__main__":
    unittest.main()
