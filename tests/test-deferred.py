#!/usr/bin/env python3
"""Deferred jobs (bin/board_deferred.py): times, validation, firing once, the board API and the real question."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import board_deferred
import board_event_execution as execution
import settings

board = execution.module('deferred_board', 'review-board.py')


class Deferred(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / 'deferred.json'
        mock = patch.object(board_deferred.settings, 'deferred_file', lambda: self.file)
        mock.start()
        self.addCleanup(mock.stop)

    def soon(self, minutes=5):
        return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()

    def test_due_forms(self):
        base = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(board_deferred.parse_due('+2w', base), base + timedelta(weeks=2))
        self.assertEqual(board_deferred.parse_due('+90m', base), base + timedelta(minutes=90))
        self.assertEqual(board_deferred.parse_due('2026-12-23T10:00+03:00'), datetime(2026, 12, 23, 7, 0, tzinfo=timezone.utc))
        local = board_deferred.parse_due('2026-12-23').astimezone()
        self.assertEqual((local.date().isoformat(), local.hour), ('2026-12-23', board_deferred.DEFAULT_HOUR))
        self.assertEqual(board_deferred.parse_due('2026-12-23 10:30').astimezone().strftime('%H:%M'), '10:30')
        with self.assertRaises(ValueError):
            board_deferred.parse_due('next tuesday')

    def test_validation(self):
        with self.assertRaises(ValueError):
            board_deferred.add('2020-01-01', 'event', 'past', '')
        with self.assertRaises(ValueError):
            board_deferred.add('+1d', 'shell', 'x', 'rm -rf /')
        with self.assertRaises(ValueError):
            board_deferred.add('+1d', 'order', '', 'text', package='bad name')
        with self.assertRaises(ValueError):
            board_deferred.add('+1d', 'order', '', '', package='foo', kind='check-order')
        with self.assertRaises(ValueError):
            board_deferred.add('+1d', 'question', 'title', '')
        order = board_deferred.add('+1d', 'order', '', 'update to 2.0', package='foo')
        self.assertEqual((order['kind'], order['title'], order['status']), ('build-order', 'build-order foo', 'waiting'))

    def test_fires_once_each_action(self):
        jobs = [board_deferred.add('+1m', 'event', 'session work', 'do X', user='lav'),
                board_deferred.add('+1m', 'order', '', 'is it still needed?', package='foo', kind='check-order'),
                board_deferred.add('+1m', 'question', 'Check', 'Still blocked?', options=['Write', 'Later'])]
        later = board_deferred.add('+3d', 'event', 'not yet', '')
        events, orders, commands = [], [], []
        add_order = lambda *a, **k: (orders.append((a, k)) or (200, {'id': 7, 'status': 'requested'}))
        event = lambda kind, task, **data: events.append((kind, data))
        with patch.object(board_deferred.subprocess, 'run', side_effect=lambda c, **k: commands.append(c)):
            moment = datetime.now(timezone.utc) + timedelta(minutes=2)
            done = board_deferred.fire_due(self.root, add_order, event, moment)
            self.assertEqual(board_deferred.fire_due(self.root, add_order, event, moment), [])  # once
        self.assertEqual(done, [j['id'] for j in jobs])
        self.assertEqual(events, [('deferred-due', {'id': jobs[0]['id'], 'title': 'session work', 'text': 'do X', 'user': 'lav'})])
        self.assertEqual(orders[0][0][:4], ('foo', 'is it still needed?', '', 'deferred'))
        self.assertEqual(orders[0][1], {'kind': 'check-order', 'attach': True})
        command = commands[0]
        self.assertEqual(command[command.index('--id') + 1], f'deferred-{jobs[2]["id"]}')
        self.assertEqual([command[i + 1] for i, c in enumerate(command) if c == '--option'], ['Write', 'Later'])
        state = {j['id']: j for j in board_deferred.jobs()}
        self.assertEqual(state[jobs[1]['id']]['result'], {'order': 7, 'order_status': 'requested'})
        self.assertEqual(state[later['id']]['status'], 'waiting')

    def test_failure_cancel_and_restart(self):
        failing = board_deferred.add('+1m', 'order', '', 'x', package='foo')
        cancelled = board_deferred.add('+1m', 'event', 'gone', '')
        self.assertTrue(board_deferred.cancel(cancelled['id']))
        self.assertIsNone(board_deferred.cancel(cancelled['id']))
        moment = datetime.now(timezone.utc) + timedelta(minutes=2)
        board_deferred.fire_due(self.root, lambda *a, **k: (409, {'error': 'busy'}), None, moment)
        state = {j['id']: j for j in board_deferred.jobs()}
        self.assertEqual((state[failing['id']]['status'], state[failing['id']]['error']), ('failed', 'RuntimeError: busy'))
        self.assertEqual(state[cancelled['id']]['status'], 'cancelled')
        stuck = board_deferred.add('+1m', 'event', 'stuck', '')
        board_deferred._claim(moment)
        self.assertEqual(board_deferred.interrupted(), [stuck['id']])
        self.assertEqual(board_deferred.overview()[0]['status'], 'failed')

    def test_question_reaches_the_board(self):
        """The real board-decision.py: the question appears on «Требуется решение» with its options."""
        (self.root / 'review-board.json').write_text('{"tasks": [], "decisions": []}\n')
        job = board_deferred.add('+1m', 'question', 'Repology', 'Still blocked?', options=['Write', 'Later'])
        board_deferred.fire_due(self.root, None, None, datetime.now(timezone.utc) + timedelta(minutes=2))
        self.assertEqual(board_deferred.jobs()[0]['status'], 'done', board_deferred.jobs()[0].get('error'))
        decisions = json.loads((self.root / 'review-board.json').read_text())['decisions']
        self.assertEqual([(d['id'], d['title'], d['options']) for d in decisions],
                         [(f'deferred-{job["id"]}', 'Repology', ['Write', 'Later'])])
        self.assertIn('Still blocked?', decisions[0]['text'])


class DeferredApi(unittest.TestCase):
    """POST/GET /api/deferred on a board without sign-in (localhost)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'review-board.json').write_text('{"tasks": []}\n')
        (self.root / 'review-events.jsonl').write_text('')
        for target, name, value in ((board_deferred.settings, 'deferred_file', lambda: self.root / 'deferred.json'),
                                    (board.Handler, 'board', board.Board(self.root)),
                                    (board.Handler, 'kerberos', None)):
            mock = patch.object(target, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), board.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def call(self, path, body=None):
        request = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                         headers={'Content-Type': 'application/json', 'Origin': self.base})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_add_list_cancel(self):
        code, job = self.call('/api/deferred', {'action': 'add', 'due': '+2w', 'kind': 'question', 'title': 'T',
                                                'text': 'check', 'options': ['A', 'B'], 'source': 'form'})
        self.assertEqual(code, 200, job)
        self.assertEqual((job['action'], job['options'], job['source']), ('question', ['A', 'B'], 'form'))
        self.assertEqual(self.call('/api/deferred', {'action': 'add', 'due': 'never', 'kind': 'event', 'title': 'x'})[0], 400)
        code, listing = self.call('/api/deferred')
        self.assertEqual([j['id'] for j in listing['jobs']], [job['id']])
        self.assertEqual(self.call('/api/deferred', {'action': 'cancel', 'id': job['id']})[1]['status'], 'cancelled')
        self.assertEqual(self.call('/api/deferred', {'action': 'cancel', 'id': job['id']})[0], 404)
        events = [json.loads(line) for line in (self.root / 'review-events.jsonl').read_text().splitlines()]
        self.assertEqual([e['kind'] for e in events], ['deferred-add'])

    def test_page(self):
        with urllib.request.urlopen(self.base + '/deferred', timeout=10) as response:
            page = response.read().decode()
        self.assertIn('<title>Packboat · Отложенные</title>', page)
        self.assertIn('/api/deferred', page)


if __name__ == '__main__':
    unittest.main()
