#!/usr/bin/env python3
"""Check local HTTP status without following canonical-host redirects."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('control', BIN.joinpath('review-board-control.py'))
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class StatusTest(unittest.TestCase):
    def test_local_responses(self):
        class Handler(BaseHTTPRequestHandler):
            code = 200

            def do_GET(self):
                self.send_response(self.code)
                if self.code == 302:
                    self.send_header('Location', 'http://127.0.0.1:1/unreachable')
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(control, 'port', server.server_port):
                    for code in (200, 302, 503):
                        with self.subTest(code=code):
                            Handler.code = code
                            self.assertEqual(control.http_status(), code)
            finally:
                server.shutdown()
                thread.join()
        with patch.object(control, 'port', server.server_port):
            self.assertIsNone(control.http_status())


if __name__ == '__main__':
    unittest.main()
