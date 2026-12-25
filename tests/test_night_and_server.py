"""Run with: python3 -m unittest discover tests"""
import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rwia_lib import config, night, server, specs


class TempRootCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Defaults only: never read or write the real config.json, queue/ or runs/.
        self.cfg = {**config.DEFAULTS, "root": tmp.name, "omlx_stats_path": ""}


class SuccessTest(TempRootCase):
    def run_task(self, result, **fields):
        path = specs.write_task(self.cfg, {"title": "t", "max_attempts": 1, **fields})
        state = {"night": "2026-01-01", "tasks": {}}
        with mock.patch("rwia_lib.executors.run", return_value=result), \
             contextlib.redirect_stdout(io.StringIO()):
            night.run_one(self.cfg, specs.parse(path), "2026-01-01", "loop", 15, state)
        (entry,) = state["tasks"].values()
        folder = "done" if entry["success"] else "failed"
        self.assertEqual(len(os.listdir(os.path.join(self.cfg["root"], "queue", folder))), 1)
        return entry["success"]

    def test_timeout_without_check_is_a_failure(self):
        self.assertFalse(self.run_task({"done": False, "reason": "wall-clock timeout"}))

    def test_done_without_check_is_trusted(self):
        self.assertTrue(self.run_task({"done": True, "reason": "task_done"}))

    def test_check_decides_when_present(self):
        self.assertTrue(self.run_task({"done": False}, success_check="true"))
        self.assertFalse(self.run_task({"done": True}, success_check="false"))


class GuardTest(TempRootCase):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.cfg))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_port
        specs.write_task(self.cfg, {"title": "keep me"})
        self.task_id = specs.pending(self.cfg)[0]["id"]

    def request(self, method, path, headers, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body, headers)
        return conn.getresponse().status

    def delete_task(self, headers):
        body = json.dumps({"id": self.task_id, "op": "delete"})
        return self.request("POST", "/api/task", headers, body)

    def test_cross_site_post_is_rejected(self):
        self.assertEqual(self.delete_task({"Origin": "https://example.com"}), 403)
        self.assertEqual(self.delete_task({"Origin": "null"}), 403)
        self.assertEqual(len(specs.pending(self.cfg)), 1)

    def test_foreign_host_is_rejected(self):
        self.assertEqual(self.request("GET", "/api/state", {"Host": f"example.com:{self.port}"}), 403)

    def test_local_ui_and_curl_still_work(self):
        self.assertEqual(self.request("GET", "/api/state", {"Host": f"localhost:{self.port}"}), 200)
        self.assertEqual(self.request("GET", "/api/state", {}), 200)
        self.assertEqual(self.delete_task({"Origin": f"http://127.0.0.1:{self.port}"}), 200)
        self.assertEqual(specs.pending(self.cfg), [])


if __name__ == "__main__":
    unittest.main()
