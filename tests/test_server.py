#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Server regression tests; uses an isolated cache and never calls a real model."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server  # noqa: E402


def test_cfg(**overrides):
    cfg = dict(server.DEFAULT_CONFIG)
    cfg.update({
        "base_url": "http://localhost:1/v1",
        "api_key": "test-key",
        "model": "test-model",
        "batch_size": 16,
        "upstream_attempts": 1,
        "retry_delay": 0,
        "fallback_budget": 5,
        "fallback_max_calls": 12,
    })
    cfg.update(overrides)
    return cfg


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_cache = server.CACHE_PATH
        self.orig_log = server.LOG_DIR
        server.CACHE_PATH = os.path.join(self.tmp.name, "cache.db")
        server.LOG_DIR = os.path.join(self.tmp.name, "logs")
        self.con = server.init_cache()

    def tearDown(self):
        self.con.close()
        server.CACHE_PATH = self.orig_cache
        server.LOG_DIR = self.orig_log
        self.tmp.cleanup()

    def cache_rows(self):
        return self.con.execute("SELECT src, dst FROM cache ORDER BY src").fetchall()

    def test_parse_translations_rejects_bad_json_length_and_null(self):
        self.assertEqual(
            server.parse_translations('```json\n{"translations": ["甲", "乙"]}\n```', 2),
            ["甲", "乙"],
        )
        self.assertEqual(
            server.parse_translations('{"translations": ["甲", null]}', 2),
            ["甲", ""],
        )
        with self.assertRaises(ValueError):
            server.parse_translations("not json", 1)
        with self.assertRaises(ValueError):
            server.parse_translations('{"translations": ["甲"]}', 2)

    def test_bad_json_splits_and_recovers(self):
        texts = ["a" * 30 + str(i) for i in range(4)]
        calls = []

        def fake_llm(cfg, chunk):
            calls.append(list(chunk))
            if len(chunk) > 1:
                raise ValueError("bad json payload")
            return ["译文:" + chunk[0]]

        cfg = test_cfg()
        with mock.patch.object(server, "call_llm", side_effect=fake_llm):
            out = server.translate_batch(cfg, texts, self.con)
        self.assertEqual(out, ["译文:" + t for t in texts])
        self.assertEqual(len(calls), 7)  # 4 fails on splits, then 4 singles succeed
        self.assertLessEqual(len(calls), cfg["fallback_max_calls"])
        self.assertEqual(len(self.cache_rows()), 4)

    def test_partial_empty_is_not_cached_or_counted_as_success(self):
        texts = ["alpha " * 5, "beta " * 5, "gamma " * 5]
        calls = []

        def fake_llm(cfg, chunk):
            calls.append(list(chunk))
            if len(chunk) == 3:
                return ["中文A", "", "中文C"]
            self.assertEqual(chunk, [texts[1]])
            return [""]

        cfg = test_cfg()
        with mock.patch.object(server, "call_llm", side_effect=fake_llm):
            out = server.translate_batch(cfg, texts, self.con)
        self.assertEqual(out, ["中文A", "", "中文C"])
        self.assertEqual(calls, [texts, [texts[1]]])
        self.assertEqual([x[0] for x in self.cache_rows()], [texts[0], texts[2]])

    def test_all_empty_is_failure_and_never_written_to_cache(self):
        texts = ["delta " * 5, "epsilon " * 5]

        def fake_llm(cfg, chunk):
            return [""] * len(chunk)

        with mock.patch.object(server, "call_llm", side_effect=fake_llm):
            out = server.translate_batch(test_cfg(), texts, self.con)
        self.assertEqual(out, ["", ""])
        self.assertEqual(self.cache_rows(), [])

    def test_slow_upstream_times_out_without_serial_fallback(self):
        hits = []

        class SlowHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(time.monotonic())
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                time.sleep(0.5)
                try:
                    body = b'{"choices":[{"message":{"content":"{\\"translations\\":[\\"x\\"]}"}}]}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            port = srv.server_address[1]
            cfg = test_cfg(
                base_url="http://127.0.0.1:%d/v1" % port,
                upstream_timeout=0.1,
                upstream_attempts=2,
                fallback_budget=1,
            )
            texts = ["slow " * 8 + str(i) for i in range(4)]
            t0 = time.monotonic()
            out = server.translate_batch(cfg, texts, self.con)
            elapsed = time.monotonic() - t0
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)
        self.assertEqual(out, ["", "", "", ""])
        self.assertLessEqual(len(hits), 2)  # whole-batch timeout is not retried per item
        self.assertLess(elapsed, 1.0)
        self.assertEqual(self.cache_rows(), [])

    def test_rate_limit_is_retried(self):
        calls = []
        err = urllib.error.HTTPError("http://upstream", 429, "Too Many Requests", {}, None)

        def fake_llm(cfg, chunk):
            calls.append(list(chunk))
            if len(calls) == 1:
                raise err
            return ["中文429"]

        with mock.patch.object(server, "call_llm", side_effect=fake_llm):
            out = server.translate_batch(test_cfg(upstream_attempts=2), ["quota " * 5], self.con)
        self.assertEqual(out, ["中文429"])
        self.assertEqual(len(calls), 2)
        err.close()

    def test_cache_hit_skips_upstream_and_misses_use_one_batch(self):
        texts = ["cached " * 5, "fresh-one " * 5, "fresh-two " * 5]
        cached_key = server.cache_key(texts[0])
        server.cache_put_many(self.con, [(cached_key, texts[0], "旧译文")])
        calls = []

        def fake_llm(cfg, chunk):
            calls.append(list(chunk))
            return ["新译文%d" % i for i in range(len(chunk))]

        with mock.patch.object(server, "call_llm", side_effect=fake_llm):
            out = server.translate_batch(test_cfg(), texts, self.con)
            self.assertEqual(out, ["旧译文", "新译文0", "新译文1"])
            self.assertEqual(calls, [texts[1:]])
            again = server.translate_batch(test_cfg(), texts, self.con)
            self.assertEqual(again, out)
            self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.cache_rows()), 3)

    def test_http_returns_partial_and_rejects_all_empty(self):
        class TestHandler(server.Handler):
            pass

        TestHandler.cfg = test_cfg()
        TestHandler.con = self.con
        srv = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        url = "http://127.0.0.1:%d/translate" % srv.server_address[1]

        def post(texts):
            req = urllib.request.Request(
                url,
                data=json.dumps({"texts": texts}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read().decode("utf-8"))

        try:
            with mock.patch.object(
                server, "call_llm",
                side_effect=lambda cfg, chunk: ["中文1", "", "中文3"] if len(chunk) == 3 else [""],
            ):
                status, body = post(["p " * 20, "q " * 20, "r " * 20])
            self.assertEqual(status, 200)
            self.assertEqual(body["translations"], ["中文1", "", "中文3"])
            self.assertEqual(len(self.cache_rows()), 2)

            with mock.patch.object(server, "call_llm", side_effect=lambda cfg, chunk: [""] * len(chunk)):
                status, body = post(["z " * 20, "y " * 20])
            self.assertEqual(status, 502)
            self.assertIn("error", body)
            self.assertEqual(len(self.cache_rows()), 2)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
