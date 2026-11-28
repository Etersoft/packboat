#!/usr/bin/env python3
"""Offline full-log API safety, completeness and authentication checks."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import base64
import importlib.util
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import board_agent_logs as logs

spec = importlib.util.spec_from_file_location('review_board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class AgentLogs(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='board-logs-', dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.queue = Path(self.temp.name)
        self.job = self.queue / 'evidence/cli-jobs/test-job'
        self.job.mkdir(parents=True)

    def handler(self, path=''):
        return SimpleNamespace(path=path, board=SimpleNamespace(directory=self.queue),
                               redirect_to_fqdn=lambda: False, authenticate=Mock(return_value=True),
                               send=Mock(), send_response=Mock(), send_header=Mock(),
                               end_headers=Mock(), wfile=io.BytesIO())

    def test_complete_large_file_chunks_download_and_live_partial_jsonl(self):
        content = ('{"message":"Привет <script>"}\n' * 80000).encode() + b'{"unfinished":'
        path = self.job / 'events.jsonl'
        path.write_bytes(content)
        offset = 0
        result = bytearray()
        while True:
            part = logs.chunk(self.queue, 'test-job', 'events.jsonl', offset)
            data = base64.b64decode(part['data_base64'])
            self.assertLessEqual(len(data), logs.CHUNK_SIZE)
            result.extend(data)
            offset = part['next_offset']
            if not part['has_more']:
                break
        self.assertEqual(result, content)
        with path.open('ab') as stream:
            stream.write(b'true}\n')
        part = logs.chunk(self.queue, 'test-job', 'events.jsonl', offset)
        self.assertEqual(base64.b64decode(part['data_base64']), b'true}\n')
        handler = self.handler()
        logs.serve(handler, {'job': ['test-job'], 'file': ['events.jsonl'], 'download': ['1']})
        self.assertEqual(handler.wfile.getvalue(), content + b'true}\n')
        handler.send_header.assert_any_call('Cache-Control', 'no-store')
        handler.send_header.assert_any_call('Content-Type', 'application/octet-stream')
        self.assertFalse(handler.send.called)

    def test_invalid_paths_and_ranges(self):
        for job in ('../test-job', '/test-job', '.', '..', 'x/y', 'x' * 97, 'a\n'):
            with self.assertRaises(ValueError):
                logs.chunk(self.queue, job, 'prompt.txt')
        for filename in ('../prompt.txt', '/etc/passwd', 'not-allowed', ''):
            with self.assertRaises(ValueError):
                logs.chunk(self.queue, 'test-job', filename)
        for offset, limit in ((-1, 1), (0, 0), (0, 65537), (True, 1)):
            with self.assertRaises(ValueError):
                logs.chunk(self.queue, 'test-job', 'prompt.txt', offset, limit)

    def test_missing_nonregular_and_symlink_at_every_level(self):
        with self.assertRaises(OSError):
            logs.chunk(self.queue, 'legacy', 'prompt.txt')
        source = self.queue / 'secret'
        source.write_text('secret')
        target = self.job / 'prompt.txt'
        target.symlink_to(source)
        with self.assertRaises(OSError):
            logs.chunk(self.queue, 'test-job', 'prompt.txt')
        target.unlink()
        os.mkfifo(target)
        with self.assertRaises(OSError):
            logs.chunk(self.queue, 'test-job', 'prompt.txt')
        target.unlink()
        target.mkdir()
        with self.assertRaises(OSError):
            logs.chunk(self.queue, 'test-job', 'prompt.txt')
        target.rmdir()
        target.write_text('allowed')
        for directory in (self.job, self.job.parent, self.job.parent.parent):
            moved = directory.with_name(directory.name + '-real')
            directory.rename(moved)
            directory.symlink_to(moved, target_is_directory=True)
            with self.assertRaises(OSError):
                logs.chunk(self.queue, 'test-job', 'prompt.txt')
            directory.unlink()
            moved.rename(directory)

    def test_truncation_empty_and_replacement(self):
        path = self.job / 'state.json'
        path.write_text('12345')
        before = logs.chunk(self.queue, 'test-job', 'state.json')
        path.write_text('')
        part = logs.chunk(self.queue, 'test-job', 'state.json', 5)
        self.assertEqual((part['offset'], part['next_offset'], part['size']), (0, 0, 0))
        other = self.job / 'new'
        other.write_text('new')
        other.replace(path)
        self.assertNotEqual(before['identity'], logs.chunk(self.queue, 'test-job', 'state.json')['identity'])

    def test_routes_require_authorization_before_read(self):
        for path in ('/agent-logs?job=test-job', '/api/agent-log?job=test-job',
                     '/api/agent-log?job=test-job&download=1', '/api/agent-activity?job=test-job'):
            handler = self.handler(path)
            handler.authenticate.return_value = False
            board.Handler.do_GET(handler)
            handler.authenticate.assert_called_once()
            self.assertFalse(handler.send.called)
            self.assertFalse(handler.send_response.called)
        for principal, allowed, expected in ((None, False, 401), ('wrong', False, 403), ('owner', True, None)):
            handler = self.handler()
            handler.headers = {}
            handler.kerberos = SimpleNamespace(accept=lambda _: (principal, None), allowed=lambda _: allowed)
            self.assertEqual(board.Handler.authenticate(handler), expected is None)
            if expected:
                self.assertEqual(handler.send.call_args.args[0], expected)

    def test_api_status_codes_and_cache(self):
        for query, expected in (('job=legacy', 404), ('job=../escape', 400),
                                ('job=test-job&offset=no', 400), ('job=test-job&file=private', 400)):
            handler = self.handler('/api/agent-log?' + query)
            board.Handler.do_GET(handler)
            self.assertEqual(handler.send.call_args.args[0], expected)
        (self.job / 'events.jsonl').write_text('safe')
        handler = self.handler('/api/agent-log?job=test-job')
        board.Handler.do_GET(handler)
        self.assertEqual(handler.send.call_args.args[0], 200)
        handler.command = 'GET'
        board.Handler.send(handler, *handler.send.call_args.args)
        handler.send_header.assert_any_call('Cache-Control', 'no-store')


if __name__ == '__main__':
    unittest.main()
