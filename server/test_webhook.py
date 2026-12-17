"""Alert webhook: a slow receiver does not block the caller (the HTTP endpoint is tested in test_api).
Run from server/:  python3 -m unittest test_webhook"""
import http.server
import json
import threading
import time
import unittest



class Receiver:
    """Local HTTP server that records every POST and answers with `status` after `delay` seconds."""

    def __init__(self, status=200, delay=0.0):
        self.posts = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.posts.append((self.headers.get("Content-Type"), json.loads(body)))
                time.sleep(delay)
                self.send_response(status)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/hook"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class NotifyTests(unittest.TestCase):
    """In-process: record_alert hands the alert to a background sender."""

    def test_record_alert_posts_without_blocking(self):
        import sys
        sys.modules.setdefault("pymongo", None)        # importing server must not need Mongo or OpenSSL
        import server
        rx = Receiver(200, delay=1.0)
        try:
            with server._settings_lock:
                server._settings["alert_webhook_url"] = rx.url
            t0 = time.time()
            server.record_alert("/mnt/voices/x.mp3", "text with Օգնություն", ["Օգնություն"])
            self.assertLess(time.time() - t0, 0.5)                    # the 1 s receiver does not hold the caller
            for _ in range(40):
                if rx.posts:
                    break
                time.sleep(0.1)
            body = rx.posts[0][1]
            self.assertEqual((body["event"], body["file"], body["keywords"]), ("recording", "/mnt/voices/x.mp3", ["Օգնություն"]))
        finally:
            with server._settings_lock:
                server._settings["alert_webhook_url"] = ""
            rx.close()


if __name__ == "__main__":
    unittest.main()
